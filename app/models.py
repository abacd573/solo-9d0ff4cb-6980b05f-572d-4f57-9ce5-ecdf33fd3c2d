"""请求/响应数据模型（Pydantic v2）。

时间字段一律使用 ``Decimal``，按十进制精确比较：在 10^9 秒量级也能区分
相隔 1 纳秒的事件（float64 在该量级的分辨率约为 10^-7 秒，无法区分）。

对外的 JSON 中时间仍然是 **数字** 而不是字符串：请求体由
``app.jsonutil.DecimalJSONRoute`` 以 ``parse_float=Decimal`` 解析，响应由
``app.jsonutil.ExactJSONResponse`` 输出无引号的十进制数字。
"""

from decimal import Decimal
from typing import Annotated

from pydantic import AfterValidator, BaseModel, Field, WithJsonSchema, model_validator


def _finite(value: Decimal) -> Decimal:
    """拒绝 NaN / Infinity（JSON 数字无法表示）。顺带把 -0 归一成 0。"""

    if not value.is_finite():
        raise ValueError("时间必须是有限数值")
    if value == 0:
        return Decimal(0)
    return value


# Pydantic 默认把 Decimal 的 JSON Schema 生成为 number/string 二选一；
# 这里显式声明为 JSON number，保证 /docs 里的请求/响应示例都是数字。
NonNegativeTime = Annotated[
    Decimal,
    AfterValidator(_finite),
    WithJsonSchema({"type": "number", "minimum": 0}),
]
PositiveTime = Annotated[
    Decimal,
    AfterValidator(_finite),
    WithJsonSchema({"type": "number", "exclusiveMinimum": 0}),
]


class PacketIn(BaseModel):
    """一个入队报文。"""

    id: str = Field(..., min_length=1, description="报文唯一标识")
    queue: int = Field(..., ge=0, le=1, description="优先级队列编号：0 或 1")
    enqueue_time: NonNegativeTime = Field(
        ..., ge=0, description="入队时刻（与其他时间字段同单位）"
    )


class PauseIn(BaseModel):
    """一次 PFC 暂停记录。duration=0 表示解除该队列暂停。"""

    queue: int = Field(..., ge=0, le=1)
    time: NonNegativeTime = Field(..., ge=0, description="暂停记录到达时刻")
    duration: NonNegativeTime = Field(
        ..., ge=0, description="暂停时长；新记录覆盖剩余时长，填 0 解除"
    )


class SimulationRequest(BaseModel):
    threshold: PositiveTime = Field(
        ..., gt=0, description="阻塞隔离阈值：连续受暂停限制满该时长才隔离"
    )
    silence: NonNegativeTime = Field(
        ..., ge=0, description="恢复静默期：隔离后静默满该时长且无暂停才恢复"
    )
    end: PositiveTime = Field(
        ..., gt=0, description="演练终点时刻，处理到该刻为止（含该刻的输入）"
    )
    packets: list[PacketIn] = Field(default_factory=list)
    pauses: list[PauseIn] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check_semantics(self) -> "SimulationRequest":
        seen: set[str] = set()
        for p in self.packets:
            if p.id in seen:
                raise ValueError(f"报文 id 重复: {p.id}")
            seen.add(p.id)
            if p.enqueue_time > self.end:
                raise ValueError(
                    f"报文 {p.id} 的入队时刻 {p.enqueue_time} 晚于演练终点 {self.end}"
                )
        for z in self.pauses:
            if z.time > self.end:
                raise ValueError(
                    f"队列 {z.queue} 在 {z.time} 的暂停记录晚于演练终点 {self.end}"
                )
        return self


class SentItem(BaseModel):
    packet_id: str
    time: NonNegativeTime


class DroppedItem(BaseModel):
    packet_id: str
    time: NonNegativeTime
    reason: str = Field(
        ...,
        description="isolation_backlog=隔离时刻丢弃的积压；isolated=隔离期间到达的新包",
    )


class QueueResult(BaseModel):
    queue: int
    sent: list[SentItem]
    dropped: list[DroppedItem]
    pending: list[str] = Field(..., description="终点当刻仍待发的报文 id（按入队顺序）")
    isolation_times: list[NonNegativeTime]
    recovery_times: list[NonNegativeTime]


class TransitionEvent(BaseModel):
    queue: int
    time: NonNegativeTime


class SimulationResponse(BaseModel):
    end: NonNegativeTime
    queues: list[QueueResult]
    isolations: list[TransitionEvent]
    recoveries: list[TransitionEvent]
    summary: dict[str, int]
