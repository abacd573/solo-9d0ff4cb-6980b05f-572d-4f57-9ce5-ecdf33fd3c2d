# PFC 看门狗双优先级队列演练服务

机房调整交换机 PFC 看门狗前，用本服务在同一出口的**两条优先级队列**上做离散事件演练：
提交带时间戳的入队记录与 PFC 暂停记录，设定阻塞隔离阈值、恢复静默期和演练终点，
观察哪些包会丢、什么时刻隔离、静默多久后恢复。

时间按**十进制精确比较**：所有时刻用 `Decimal` 解析与运算，不做浮点近似、不设容差。
因此按秒记录的日志即使处在 `10^9`（十亿）秒量级，也能准确区分相隔 **1 纳秒**
（`0.000000001` 秒）的事件。

## 一、模拟规则口径

所有时间字段同单位（建议秒；毫秒、微秒亦可），均为非负数，JSON 中以**数字**给出。

1. **同刻处理顺序**：同一时刻先按输入顺序应用全部入队/暂停记录更新队列与暂停状态，
   再统一判定隔离或恢复，最后才处置报文。
2. **暂停覆盖**：新暂停记录覆盖该队列的剩余暂停时长（`pause_until = time + duration`）；
   `duration = 0` 立即解除暂停。
3. **隔离条件**：队列有包待发、且连续受暂停限制累计满 `threshold` 才隔离。
   - 连续计时从「暂停中且积压非空」开始；暂停解除或积压清空即清零；
   - 暂停自然到期时刻**恰好等于**阈值时刻时，按**先解停**处理（不隔离），积压立即发出；
   - 暂停到期比阈值晚 1 纳秒，也会在阈值时刻先隔离并丢弃积压（不会被误当作同刻而放行）。
4. **隔离处置**：隔离时刻丢弃全部积压（原因 `isolation_backlog`）；隔离期间到达的新包
   一律丢弃（原因 `isolated`）；另一级队列不受影响，照常转发。
5. **静默与恢复**：隔离时刻开始计静默（`silence_until = 隔离时刻 + silence`）；
   隔离期间每收到一条**正时长**暂停，静默重新起算；`duration=0` 只解停、不重算静默。
   暂停已结束**且**静默期满，队列才恢复。
6. **同刻撞车细则**（均遵循「先输入、后判定、再处置」）：
   - 恢复当刻入队的包仍按隔离期间到达丢弃，随后队列恢复；
   - 恢复当刻之后 1 纳秒入队的包，按恢复后的队列状态处置（可立即发出）；
   - 解停（自然到期或 `duration=0`）与阈值同刻：解停优先，不隔离。
7. **终点处理**：处理到 `end` 当刻（含该刻的输入与判定）；晚于 `end` 的输入返回 422。
   终点仍被暂停的报文保留在 `pending` 中。
8. **长间隔不扫描**：纯事件驱动。每个队列的内部事件只有三个候选时刻——
   暂停到期、达到隔离阈值（`streak_start + threshold`）、静默期满；
   主循环每次直接跳到下一个输入时刻或下一个内部事件时刻，时间跨度再大也不逐毫秒推进
   （`tests/test_engine.py::test_long_interval_with_nanosecond_events_still_event_jumps`
   用终点 `10^9`、稀疏事件验证；实测 `10^12` 终点约 6 ms 返回）。

## 二、时间精度（本次修复重点）

原实现把时间存成 `float`，比较时带 `1e-9` 容差，并直接使用 FastAPI/Pydantic 的默认
JSON 解析。这在 `10^9` 秒量级会造成两类错误：

| 场景 | 原实现（float + 1e-9） | 现实现（Decimal 精确） |
| --- | --- | --- |
| `t=10^9` 与 `t=10^9+1ns` 两个包 | float 下两者相等、且 1ns ≤ 容差 → 并成同刻 | 两个独立时刻，分别处置 |
| 暂停到期比阈值晚 1ns | 到期与阈值被判同刻 → 解停优先、积压误发 | 阈值先到 → 隔离并丢弃积压 |
| 恢复 1ns 后入队 | 与恢复时刻并作同刻 → 按隔离误丢 | 按恢复后状态正常发出 |

修复方式：

- **请求解析**：`app/jsonutil.py::DecimalJSONRoute` 在路由层用
  `json.loads(..., parse_float=Decimal, parse_int=Decimal)` 精确解析请求体，并覆盖
  `request._json`，FastAPI 不会再用 float 重新解析；
- **引擎计算**：`app/engine.py` 全程 `Decimal` 比较（`>=` / `<`），加法在 60 位
  十进制精度上下文中进行，彻底移除 `EPS = 1e-9` 容差；
- **响应输出**：`ExactJSONResponse` 将 `Decimal` 渲染为**无引号**的十进制数字，
  不经 float、不科学计数法、不丢末尾有效位；同时继承 `JSONResponse`，所以
  `/docs` 里的响应 schema 仍是完整的 `SimulationResponse` 结构；
- **非法数字**：`NaN` / `Infinity` 不是合法 JSON 数字，返回 422 而不是 500。

请求与结果中的时间**仍然都是 JSON 数字**，例如：

```json
{"end": 1000000020,
 "queues": [{"queue": 0,
             "sent": [{"packet_id": "b", "time": 1000000015.000000001}],
             "dropped": [{"packet_id": "a", "time": 1000000010, "reason": "isolation_backlog"}],
             "pending": [], "isolation_times": [1000000010], "recovery_times": [1000000015]}],
 "isolations": [{"queue": 0, "time": 1000000010}],
 "recoveries": [{"queue": 0, "time": 1000000015}],
 "summary": {"sent": 1, "dropped": 1, "pending": 0}}
```

## 三、目录结构

```
app/
  models.py    # Pydantic v2 请求/响应模型与语义校验（Decimal 时间）
  engine.py    # 离散事件演练引擎（无框架依赖，可单测）
  jsonutil.py  # Decimal 精确 JSON 解析 / 无引号数字响应
  main.py      # FastAPI 路由（/simulate、/health、/docs）
tests/         # 引擎 21 项 + API 10 项自测
examples/sample_request.json
Dockerfile
.dockerignore
docker-compose.yml
requirements.txt
```

## 四、启动方式

### Docker Compose（题目要求）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000/docs ，在 POST /simulate 上 Try it out
```

镜像基于 `python:3.11-slim`，以非 root 用户运行；`docker-compose.yml` 含
`/health` 健康检查与 `restart: unless-stopped`。

### 本地直接运行

```bash
python -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
uvicorn app.main:app --host 0.0.0.0 --port 8000
# 试跑：
curl -X POST http://localhost:8000/simulate \
  -H 'Content-Type: application/json' \
  --data @examples/sample_request.json
```

## 五、请求与响应

请求字段：`threshold`（>0）、`silence`（≥0）、`end`（>0）、`packets[]`、`pauses[]`。
报文对象：`id`（全局唯一）、`queue`（0/1）、`enqueue_time`；
暂停对象：`queue`、`time`、`duration`（0 表示解除）。所有时间均为 JSON 数字。

响应按队列给出：

- `sent`：发出的包及发出时刻；
- `dropped`：丢弃的包、时刻与原因（`isolation_backlog` / `isolated`）；
- `pending`：终点当刻仍待发的包 id（入队顺序）；
- `isolation_times` / `recovery_times`：隔离与恢复时刻；
- 顶层另汇总 `isolations`、`recoveries` 事件流与 `summary` 计数。

## 六、自测记录（实测）

环境：Python 3.11.2，FastAPI 0.165.0，uvicorn 0.55.0，pydantic 2.14.4，pytest 9.2.0。

```
$ python -m pytest tests/ -q
31 passed in 0.79s
```

新增的纳秒级边界用例（均在 `t = 10^9` 量级）：

- `test_one_nanosecond_apart_packets_are_not_same_moment_at_1e9`
- `test_one_nanosecond_decides_unpause_beats_isolation_at_1e9`
  （同刻解停不隔离 / 晚 1ns 隔离 / 早 1ns 放行）
- `test_recovery_moment_packet_dropped_but_one_nanosecond_later_sent`
- `test_silence_expiry_one_nanosecond_late_still_isolated`
- `test_times_are_decimal_not_float`
- API 侧：`test_response_times_are_json_numbers_not_strings`、
  `test_request_1ns_apart_at_1e9_not_merged_over_http`、
  `test_end_and_isolation_times_roundtrip_as_numbers` 等。

真实 HTTP 实测（本地 uvicorn，等价容器启动链路）：

| 场景（`base = 10^9`） | 结果 |
| --- | --- |
| 暂停到期 = 阈值 = `base+10` | 不隔离，包 `base+10` 发出 |
| 暂停到期 = `base+10+1ns` | `base+10` 隔离，积压丢弃 |
| 暂停到期 = `base+10-1ns` | 不隔离，`base+10-1ns` 发出 |
| 两个包相隔 1ns | 分别按各自时刻发出，文本保留 `...000000001` |
| 恢复 = `base+15` | 恢复当刻入队包按 `isolated` 丢弃；`base+15+1ns` 入队包正常发出 |
| 终点 `10^12` | 约 6 ms 返回，事件跳变未扫描 |

另做过 3000 组随机输入的不变量检查：每个包恰好出现在
`sent`/`dropped`/`pending` 之一，隔离/恢复时刻成对且单调，积压丢弃时刻必为隔离时刻。

示例 `examples/sample_request.json`：队列 0 在 t=10 隔离、t=15 恢复，
p0/p1 作为积压丢弃、p2 在隔离期间丢弃，p3(t=38)/p4(t=40) 恢复后发出；
队列 1 的 q0 在 t=2 正常发出。

## 七、余项与限制

- 本沙箱**没有 Docker 守护进程**（`docker` 命令不存在），因此无法实际执行
  `docker compose up --build`。已做等价验证：按 `.dockerignore` 复制构建上下文，
  用干净虚拟环境仅按 `requirements.txt` 安装依赖并启动同一个
  `uvicorn app.main:app`，`/health`、`/docs`、`/openapi.json`、`POST /simulate`
  均实测通过；Dockerfile/Compose 本身仍需在有 Docker 的机器上构建确认。
- 模型固定为同一出口两条队列（`queue` 仅接受 0/1）；如需 N 条队列可放开枚举，
  引擎本身按 `states` 列表泛化，改动只在模型层。
- 没有报文长度/带宽建模，报文发出不占线速时间，即同刻可按 FIFO 批量发出。
- 请求体整体读入内存解析（未做流式/体积上限），适合演练规模日志。
