"""API 级自测：/docs 所需的 FastAPI 路由与校验。"""

import json
from decimal import Decimal

from fastapi.testclient import TestClient

from app.main import app

client = TestClient(app)


def _json_exact(response):
    """像真实调用方一样解析，但用 Decimal 保留响应文本中的完整十进制精度。

    （标准 ``response.json()`` 会走 float64，10^9 量级的 1 纳秒会被抹掉——
    这正是本服务要避免的失真。）
    """

    return json.loads(response.text, parse_float=Decimal, parse_int=Decimal)


def test_health_and_index():
    assert client.get("/health").json() == {"status": "ok"}
    payload = client.get("/").json()
    assert payload["service"] == "pfc-watchdog-drill"
    assert "example_payload" in payload


def test_openapi_available_for_docs():
    spec = client.get("/openapi.json").json()
    assert spec["info"]["title"] == "PFC 看门狗双优先级队列演练"
    assert "/simulate" in spec["paths"]


def test_simulate_endpoint_full_flow():
    body = {
        "threshold": 10,
        "silence": 5,
        "end": 100,
        "packets": [
            {"id": "p0", "queue": 0, "enqueue_time": 0},
            {"id": "p1", "queue": 0, "enqueue_time": 4},
            {"id": "q0", "queue": 1, "enqueue_time": 2},
            {"id": "p2", "queue": 0, "enqueue_time": 15},
            {"id": "p3", "queue": 0, "enqueue_time": 30},
        ],
        "pauses": [{"queue": 0, "time": 0, "duration": 12}],
    }
    r = client.post("/simulate", json=body)
    assert r.status_code == 200
    data = r.json()
    q0, q1 = data["queues"]
    assert q0["isolation_times"] == [10]
    assert q0["recovery_times"] == [15]
    assert {d["packet_id"] for d in q0["dropped"]} == {"p0", "p1", "p2"}
    assert q0["sent"] == [{"packet_id": "p3", "time": 30}]
    assert q1["sent"] == [{"packet_id": "q0", "time": 2}]
    assert data["summary"] == {"sent": 2, "dropped": 3, "pending": 0}
    assert data["isolations"] == [{"queue": 0, "time": 10}]
    assert data["recoveries"] == [{"queue": 0, "time": 15}]


def test_simulate_validation_error_returns_422():
    r = client.post(
        "/simulate",
        json={
            "threshold": 0,  # 必须 > 0
            "silence": 5,
            "end": 10,
            "packets": [],
            "pauses": [],
        },
    )
    assert r.status_code == 422


# ---------------------------------------------------------------------------
# 十进制精确 JSON：请求与结果中的时间都是 JSON 数字（不带引号），
# 且 10^9 量级下的 1 纳秒间隔经 HTTP 往返不失真。
# ---------------------------------------------------------------------------

BASE = 1_000_000_000
NANO_RAW = b'{"threshold":10,"silence":5,"end":1000000020,' \
    b'"packets":[' \
    b'{"id":"a","queue":0,"enqueue_time":1000000000},' \
    b'{"id":"b","queue":0,"enqueue_time":1000000000.000000001}],' \
    b'"pauses":[]}'


def _post_raw(raw: bytes):
    return client.post(
        "/simulate", content=raw, headers={"content-type": "application/json"}
    )


def test_response_times_are_json_numbers_not_strings():
    """响应里的时间字段必须是 JSON 数字（无引号），可直接用数值解析。"""
    r = _post_raw(NANO_RAW)
    assert r.status_code == 200
    data = _json_exact(r)
    # 断言原始文本中没有被引号包裹的时间值。
    assert '"time": "' not in r.text
    assert data["queues"][0]["sent"] == [
        {"packet_id": "a", "time": Decimal(BASE)},
        {"packet_id": "b", "time": Decimal(BASE) + Decimal("0.000000001")},
    ]
    # 单独检查 b 的原始数字文本精确保留 1 纳秒。
    assert "1000000000.000000001" in r.text


def test_request_1ns_apart_at_1e9_not_merged_over_http():
    """经 HTTP 提交的 1 纳秒间隔事件不会被并成同刻，两个包分别处置。"""
    r = _post_raw(NANO_RAW)
    assert r.status_code == 200
    sent = _json_exact(r)["queues"][0]["sent"]
    assert [item["packet_id"] for item in sent] == ["a", "b"]
    assert sent[0]["time"] == Decimal(BASE)
    assert sent[1]["time"] == Decimal(BASE) + Decimal("0.000000001")


def test_end_and_isolation_times_roundtrip_as_numbers():
    """阈值/静默/隔离时刻在 10^9 量级按十进制精确返回。"""
    raw = (
        b'{"threshold":10,"silence":5,"end":1000000010.000000002,'
        b'"packets":[{"id":"a","queue":0,"enqueue_time":1000000000}],'
        b'"pauses":[{"queue":0,"time":1000000000,"duration":10.000000001}]}'
    )
    r = _post_raw(raw)
    assert r.status_code == 200
    data = _json_exact(r)
    assert data["end"] == Decimal(BASE) + Decimal("10.000000002")
    assert data["isolations"] == [{"queue": 0, "time": Decimal(BASE) + Decimal(10)}]
    assert data["queues"][0]["dropped"] == [
        {
            "packet_id": "a",
            "time": Decimal(BASE) + Decimal(10),
            "reason": "isolation_backlog",
        }
    ]


def test_non_finite_json_numbers_rejected_as_422():
    """NaN / Infinity 不是合法 JSON 数字，应返回 422（而非 500）。"""
    for token in (b"Infinity", b"NaN"):
        raw = (
            b'{"threshold":10,"silence":5,"end":' + token + b',"packets":[],"pauses":[]}'
        )
        assert _post_raw(raw).status_code == 422


def test_malformed_json_still_422():
    assert _post_raw(b"{bad").status_code == 422


def test_openapi_response_schema_is_simulation_response():
    """/docs 里 /simulate 的 200 响应仍展示完整结构化 schema。"""
    spec = client.get("/openapi.json").json()
    ok = spec["paths"]["/simulate"]["post"]["responses"]["200"]
    schema = ok["content"]["application/json"]["schema"]
    assert schema == {"$ref": "#/components/schemas/SimulationResponse"}
    # 时间字段在 schema 中声明为 number。
    assert (
        spec["components"]["schemas"]["PacketIn"]["properties"]["enqueue_time"]["type"]
        == "number"
    )
    assert (
        spec["components"]["schemas"]["SimulationResponse"]["properties"]["end"]["type"]
        == "number"
    )
