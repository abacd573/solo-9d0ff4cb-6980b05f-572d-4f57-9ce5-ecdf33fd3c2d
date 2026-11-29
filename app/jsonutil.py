"""JSON 数字的精确解析与无引号输出。

默认的 ``json.loads`` 会把 ``1000000000.000000001`` 解析成 float64
（该量级的分辨率约 10^-7 秒），1 纳秒的间隔当场丢失。这里：

* ``DecimalJSONRoute``  —— 路由级把请求体以 ``parse_float=Decimal`` /
  ``parse_int=Decimal`` 解析，得到精确的十进制数；同时用结果覆盖
  ``request._json``，避免 FastAPI 再次用 float 解析。
* ``ExactJSONResponse`` —— 用 ``Decimal`` 原样输出为 JSON **数字**
  （不加引号、不经 float），并保留整数的无小数点写法。
"""

from __future__ import annotations

import json
from decimal import Decimal
from typing import Any

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from starlette.responses import Response


def load_exact(raw: bytes | str) -> Any:
    """按十进制精确解析 JSON：所有数字（含整数）都成为 Decimal。

    NaN / Infinity 不是合法 JSON 数字，直接拒绝（否则会在错误响应里
    产生无法序列化的值）。
    """

    return json.loads(
        raw,
        parse_float=Decimal,
        parse_int=Decimal,
        parse_constant=_reject_constant,
    )


class NonFiniteNumber(ValueError):
    """请求 JSON 中出现 NaN / Infinity（标准 JSON 不允许）。"""


def _reject_constant(name: str) -> Any:
    raise NonFiniteNumber(name)


class DecimalJSONRoute(APIRoute):
    """把 JSON 请求体解析成 Decimal 的 APIRoute。

    FastAPI 默认在路由内部调用 ``request.json()``（float）。这里先精确解析，
    再用结果覆盖同一请求对象的 ``_json`` 缓存，让 FastAPI 复用精确值。
    使用标准 ``Request`` 而非子类，以避免 ``BaseHTTPMiddleware`` 重新包装请求后
    状态丢失。
    """

    def get_route_handler(self):
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            content_type = request.headers.get("content-type", "")
            if "json" in content_type.lower():
                raw = await request.body()
                if raw:
                    try:
                        body = load_exact(raw)
                    except NonFiniteNumber as exc:
                        # 明确按非法 JSON 数字处理，避免 NaN/Infinity 进入校验错误响应
                        # 后再因无法序列化成 500。
                        raise RequestValidationError(
                            [
                                {
                                    "type": "json_invalid",
                                    "loc": ("body",),
                                    "msg": f"JSON 数字必须是有限值：{exc}",
                                    "input": {},
                                }
                            ]
                        ) from exc
                    except ValueError:
                        # 其他语法错误交给 FastAPI 的默认解析路径产生规范的 422。
                        body = None
                    if body is not None:
                        # 覆盖 Starlette 的默认 json 解析（它用 float）。
                        request._json = body  # type: ignore[attr-defined]
            return await original(request)

        return handler


def _format_decimal(value: Decimal) -> str:
    """把 Decimal 写成精确的十进制数字文本（无引号、不科学计数、不舍入）。

    不用 ``Decimal.normalize()``：它受当前上下文精度（默认 28 位）约束，
    对有效数字更多的输入会静默舍入。这里只做末尾零的字符串清理。
    """

    if value == 0:
        return "0"
    text = format(value, "f")  # 精确展开，不使用科学计数法
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text


def _render(value: Any) -> str:
    """把 JSON 兼容结构序列化；Decimal 写成无引号的十进制数字。"""

    if isinstance(value, Decimal):
        if not value.is_finite():
            raise ValueError("JSON 不能表示非有限数值")
        return _format_decimal(value)
    if isinstance(value, dict):
        return (
            "{"
            + ",".join(
                json.dumps(str(k), ensure_ascii=False) + ":" + _render(v)
                for k, v in value.items()
            )
            + "}"
        )
    if isinstance(value, (list, tuple)):
        return "[" + ",".join(_render(v) for v in value) + "]"
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class ExactJSONResponse(JSONResponse):
    """以 JSON 数字原样输出 Decimal 的 JSONResponse。

    继承 ``JSONResponse``（而非裸 ``Response``）是为了让 FastAPI 的
    OpenAPI 生成器认出这是 JSON 响应，从而在 /docs 中给出 ``SimulationResponse``
    的结构；``render`` 仍按精确十进制输出、不加引号。
    """

    def render(self, content: Any) -> bytes:
        return _render(content).encode("utf-8")
