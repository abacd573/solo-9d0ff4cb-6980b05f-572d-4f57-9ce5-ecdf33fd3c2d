"""PFC 看门狗双优先级队列演练引擎（离散事件驱动）。

语义要点
========
1. 同一时刻先按输入顺序更新入队/暂停状态，再统一判定隔离或恢复，最后处置报文；
2. 新暂停记录覆盖该队列的剩余暂停时长，duration=0 立即解除；
3. 队列有包待发且“连续受暂停限制”累计满阈值才隔离；暂停解除或积压清空则连续计时清零；
   暂停解除与阈值恰好同刻时，解停优先，不隔离（积压立即发出）；
4. 隔离时丢弃全部积压，隔离期间的新包一律丢弃，另一级队列照常转发；
5. 隔离时刻开始计静默；隔离期间收到正时长暂停则静默重新起算；
6. 暂停已结束且静默期满，队列才恢复为可转发；恢复当刻入队的包仍按隔离丢弃；
7. 未暂停且未隔离的报文立即发出；
8. 长间隔通过事件跳变处理，绝不逐毫秒扫描——每次只推进到下一个输入时刻或
   下一个队列内部事件（暂停到期 / 达隔离阈值 / 静默期满）。

时间精度
========
所有时刻均为 ``Decimal``，按十进制精确比较，不存在浮点容差。因此像
``1000000000`` 与 ``1000000000.000000001``（相差 1 纳秒）这样的事件不会被
误并为同刻——float64 在 10^9 量级的分辨率约为 10^-7，无法区分。
"""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass, field
from decimal import Decimal, localcontext

from .models import SimulationRequest

# 十进制运算精度。1e9 量级 + 1 纳秒仅需 19 位有效数字；这里留足余量，
# 保证暂停到期 / 阈值 / 静默期满等加法运算不产生舍入。
PRECISION = 60


@dataclass
class Packet:
    id: str
    enqueue_time: Decimal


@dataclass
class QState:
    queue: int
    # 待发积压（FIFO）。未暂停未隔离时不会停留。
    pending: deque[Packet] = field(default_factory=deque)
    # 暂停到期时刻；None 表示当前未暂停。
    pause_until: Decimal | None = None
    isolated: bool = False
    # 连续受暂停限制（有包待发且处于暂停中）的累计起始时刻；None 表示计时已清零。
    streak_start: Decimal | None = None
    # 隔离后的静默期满时刻；仅在隔离态有意义。
    silence_until: Decimal | None = None

    sent: list[dict] = field(default_factory=list)
    dropped: list[dict] = field(default_factory=list)
    isolation_times: list[Decimal] = field(default_factory=list)
    recovery_times: list[Decimal] = field(default_factory=list)


def simulate(req: SimulationRequest) -> dict:
    """执行演练，返回可直接装入 SimulationResponse 的字典。"""

    # 加法（暂停到期、阈值、静默期满）也按高精度十进制进行，避免默认
    # 28 位有效数字在大时间量级上引入舍入。
    with localcontext() as ctx:
        ctx.prec = PRECISION
        return _simulate(req)


def _simulate(req: SimulationRequest) -> dict:
    """演练主体（在 simulate() 设定的十进制精度上下文中执行）。"""

    states = [QState(queue=0), QState(queue=1)]

    # 全部输入按时刻归并；同一时刻的入队记录先于暂停记录应用，
    # 同类记录沿用请求列表中的先后顺序（sorted 为稳定排序）。
    inputs: list[tuple[Decimal, int, object]] = []
    for p in req.packets:
        inputs.append((p.enqueue_time, 0, p))
    for z in req.pauses:
        inputs.append((z.time, 1, z))
    inputs.sort(key=lambda x: (x[0], x[1]))

    cur = Decimal(0)  # 当前已处理到的时刻

    # ---------- 基础动作 ----------

    def expire_pause(q: QState, t: Decimal) -> None:
        """暂停自然到期：解除暂停并清空连续限制计时。"""
        q.pause_until = None
        q.streak_start = None

    def isolate(q: QState, t: Decimal) -> None:
        """隔离队列：丢弃全部积压，开始静默计时。"""
        q.isolated = True
        q.streak_start = None
        while q.pending:
            pkt = q.pending.popleft()
            q.dropped.append(
                {"packet_id": pkt.id, "time": t, "reason": "isolation_backlog"}
            )
        # 隔离即开始计静默。
        q.silence_until = t + req.silence
        q.isolation_times.append(t)

    def drop_isolated_arrivals(q: QState, t: Decimal) -> None:
        """隔离期间到达（或残留待处置）的报文一律丢弃。"""
        while q.pending:
            pkt = q.pending.popleft()
            q.dropped.append(
                {"packet_id": pkt.id, "time": t, "reason": "isolated"}
            )

    def recover(q: QState, t: Decimal) -> None:
        """恢复为可转发状态。"""
        q.isolated = False
        q.silence_until = None
        q.streak_start = None
        q.recovery_times.append(t)

    def dispatch(q: QState, t: Decimal) -> None:
        """未暂停且未隔离：待发报文立即全部发出（同一出口，按入队顺序）。"""
        while q.pending:
            pkt = q.pending.popleft()
            q.sent.append({"packet_id": pkt.id, "time": t})

    def evaluate(q: QState, t: Decimal) -> None:
        """在时刻 t 的统一状态判定与报文处置（先判定隔离/恢复，后处置包）。"""
        # 1) 暂停自然到期优先（同刻暂停结束与阈值撞车时，按“已解除”处理，不隔离）。
        if q.pause_until is not None and t >= q.pause_until:
            expire_pause(q, t)

        # 2) 隔离判定：非隔离、有积压、处于暂停、连续受限满阈值。
        if (
            not q.isolated
            and q.pending
            and q.pause_until is not None
            and q.streak_start is not None
            and t - q.streak_start >= req.threshold
        ):
            isolate(q, t)

        # 3) 隔离期间的新包先丢弃（输入阶段只入队，处置统一在这里发生）。
        #    恢复当刻入队的包仍在“隔离期间”，因此也在这里被丢弃。
        if q.isolated:
            drop_isolated_arrivals(q, t)

        # 4) 恢复判定：暂停已结束（或已到期）且静默期满。
        if (
            q.isolated
            and (q.pause_until is None or t >= q.pause_until)
            and q.silence_until is not None
            and t >= q.silence_until
        ):
            recover(q, t)

        # 5) 未暂停且未隔离的报文立即发出。
        if not q.isolated and q.pause_until is None:
            dispatch(q, t)

    # ---------- 事件跳变：只看三个内部候选时刻 ----------

    def next_internal(q: QState) -> Decimal | None:
        """返回该队列严格晚于 cur 的下一个内部事件时刻；无则 None。"""
        candidates: list[Decimal] = []
        if not q.isolated:
            # 活跃队列：暂停到期，以及（有积压且受限计时中）达到阈值的时刻。
            if q.pause_until is not None and q.pause_until > cur:
                candidates.append(q.pause_until)
            if (
                q.pending
                and q.pause_until is not None
                and q.streak_start is not None
            ):
                threshold_at = q.streak_start + req.threshold
                if threshold_at > cur and q.pause_until > cur:
                    candidates.append(threshold_at)
        else:
            # 隔离队列：暂停到期与静默期满，任一到达都需重新评估恢复条件。
            if q.pause_until is not None and q.pause_until > cur:
                candidates.append(q.pause_until)
            if q.silence_until is not None and q.silence_until > cur:
                candidates.append(q.silence_until)
        return min(candidates) if candidates else None

    def apply_input(q: QState, item, t: Decimal) -> None:
        """按输入顺序只更新队列/暂停状态，报文处置留给之后的统一判定。"""
        from .models import PacketIn, PauseIn

        if isinstance(item, PacketIn):
            q.pending.append(Packet(id=item.id, enqueue_time=t))
            # 入队时若已处于暂停：积压从空变非空，连续受限计时从此刻起算。
            if (
                not q.isolated
                and q.pause_until is not None
                and q.streak_start is None
                and len(q.pending) == 1
            ):
                q.streak_start = t
            return

        assert isinstance(item, PauseIn)
        if item.duration > 0:
            q.pause_until = t + item.duration  # 覆盖剩余暂停时长
            if q.isolated:
                # 隔离期间收到正时长暂停：静默重新起算。
                q.silence_until = t + req.silence
            elif q.pending and q.streak_start is None:
                # 暂停中的队列又来包，连续计时从该包到达起。
                q.streak_start = t
        else:
            # duration=0：立即解除（同刻稍后的统一判定会放行积压）。
            q.pause_until = None
            if not q.isolated:
                q.streak_start = None

    # ---------- 主循环：输入事件 + 内部事件，按时刻合并推进 ----------

    idx = 0
    while idx < len(inputs) or any(
        next_internal(q) is not None for q in states
    ):
        next_input_t = inputs[idx][0] if idx < len(inputs) else None
        internal_times = [
            nt for nt in (next_internal(q) for q in states) if nt is not None
        ]
        next_internal_t = min(internal_times) if internal_times else None

        # 内部事件严格早于下一输入才单独跳变；同刻则走输入分支——
        # 同刻必须先按输入顺序更新队列/暂停，再统一判定（evaluate 会覆盖全部内部条件）。
        if (
            next_internal_t is not None
            and (next_input_t is None or next_internal_t < next_input_t)
        ):
            # 纯内部跳变（长间隔在这里直接跨越，不做逐毫秒扫描）。
            cur = next_internal_t
            if cur > req.end:
                break
            for q in states:
                evaluate(q, cur)
            continue

        assert next_input_t is not None
        # 跳到下一个输入时刻；同刻的所有输入先顺序应用，再统一判定处置。
        cur = next_input_t
        if cur > req.end:
            break
        while idx < len(inputs) and inputs[idx][0] == cur:
            _, _, item = inputs[idx]
            apply_input(states[item.queue], item, cur)
            idx += 1
        for q in states:
            evaluate(q, cur)

    # ---------- 终点当刻的最终处置（end 时刻的输入已在上面处理） ----------
    # 若最后一个事件早于 end，仍需把状态推进到 end 当刻再收尾。
    for q in states:
        evaluate(q, req.end)

    queues_out: list[dict] = []
    isolations: list[dict] = []
    recoveries: list[dict] = []
    summary = {"sent": 0, "dropped": 0, "pending": 0}

    for q in states:
        for t_iso in q.isolation_times:
            isolations.append({"queue": q.queue, "time": t_iso})
        for t_rec in q.recovery_times:
            recoveries.append({"queue": q.queue, "time": t_rec})
        queues_out.append(
            {
                "queue": q.queue,
                "sent": q.sent,
                "dropped": q.dropped,
                "pending": [pkt.id for pkt in q.pending],
                "isolation_times": q.isolation_times,
                "recovery_times": q.recovery_times,
            }
        )
        summary["sent"] += len(q.sent)
        summary["dropped"] += len(q.dropped)
        summary["pending"] += len(q.pending)

    return {
        "end": req.end,
        "queues": queues_out,
        "isolations": isolations,
        "recoveries": recoveries,
        "summary": summary,
    }
