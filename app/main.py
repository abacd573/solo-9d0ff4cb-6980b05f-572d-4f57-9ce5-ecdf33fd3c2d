"""FastAPI 入口：PFC 看门狗双优先级队列演练。

启动后访问：
  - Swagger 试跑：/docs
  - 健康检查：  /health
  - 演练接口：  POST /simulate
"""

from typing import Any

from fastapi import APIRouter, FastAPI

from .engine import simulate
from .jsonutil import DecimalJSONRoute, ExactJSONResponse
from .models import SimulationRequest, SimulationResponse

app = FastAPI(
    title="PFC 看门狗双优先级队列演练",
    default_response_class=ExactJSONResponse,
    version="1.1.0",
    description=(
        "对同一出口的两条优先级队列做离散事件演练：提交带时间戳的入队和暂停记录，"
        "设定阻塞阈值、恢复静默期和演练终点，观察报文发出/丢弃/待发以及隔离、恢复时刻。"
        "时间按十进制精确比较（10^9 量级仍能区分 1 纳秒），长间隔按事件跳变推进，"
        "不逐毫秒扫描。"
    ),
)

# 路由级使用 Decimal 精确 JSON 解析（请求体中的数字不会先经过 float64）。
router = APIRouter(route_class=DecimalJSONRoute)

EXAMPLE_PAYLOAD: dict = {
    "threshold": 10,
    "silence": 5,
    "end": 100,
    "packets": [
        {"id": "p0", "queue": 0, "enqueue_time": 0},
        {"id": "p1", "queue": 0, "enqueue_time": 4},
        {"id": "q0", "queue": 1, "enqueue_time": 2},
        {"id": "p2", "queue": 0, "enqueue_time": 15},
        {"id": "p3", "queue": 0, "enqueue_time": 30},
        {"id": "p4", "queue": 0, "enqueue_time": 40},
    ],
    "pauses": [
        {"queue": 0, "time": 0, "duration": 12},
        {"queue": 0, "time": 20, "duration": 3},
        {"queue": 0, "time": 30, "duration": 8},
    ],
}


@router.get("/health")
def health() -> dict:
    return {"status": "ok"}


@router.post(
    "/simulate",
    response_model=SimulationResponse,
    response_class=ExactJSONResponse,
)
def run_simulation(req: SimulationRequest) -> Any:
    """执行一次完整演练并返回各队列的发出、丢弃、待发明细与状态变迁时刻。

    请求体中的数字按十进制精确解析；响应中的时间同样是 JSON 数字，
    不带引号，也不会经 float64 失真。
    """
    # 用响应模型校验一次，但返回 python 模式（保留 Decimal）交给
    # ExactJSONResponse 原样输出数字——直接走 response_model 序列化会把
    # Decimal 变成字符串。
    result = SimulationResponse.model_validate(simulate(req))
    return ExactJSONResponse(content=result.model_dump(mode="python"))


@router.get("/")
def index() -> dict:
    return {
        "service": "pfc-watchdog-drill",
        "docs": "/docs",
        "example_payload": EXAMPLE_PAYLOAD,
    }


app.include_router(router)
