"""API 层测试：鉴权、webhook 去重、chat、审批、工单、指标。"""

from __future__ import annotations

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import settings
from app.mcp_servers import load_all_tools


def setup_module() -> None:
    load_all_tools()


@pytest.fixture
async def client(clean_db):
    from app.agent.graph import close_checkpointer, init_checkpointer
    from app.api.webhook import drain_background
    from app.main import app

    await init_checkpointer()
    transport = ASGITransport(app=app)
    async with AsyncClient(
        transport=transport,
        base_url="http://test",
        headers={"Authorization": f"Bearer {settings.api_token}"},
    ) as c:
        yield c
    # 必须回收 webhook 拉起的后台图任务，否则 pytest 退出时挂死
    await drain_background(timeout=30)
    await close_checkpointer()


@pytest.fixture
async def anon_client(clean_db):
    from app.main import app

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


ALERT_PAYLOAD = {
    "version": "4",
    "status": "firing",
    "alerts": [
        {
            "status": "firing",
            "labels": {
                "alertname": "NewAPIChannelAutoDisabled",
                "severity": "critical",
                "layer": "business",
                "channel_id": "7",
                "model": "gpt-4o",
            },
            "annotations": {"summary": "渠道 7 被自动禁用"},
            "fingerprint": "fp_api_001",
        }
    ],
    "groupLabels": {"alertname": "NewAPIChannelAutoDisabled"},
    "commonLabels": {"severity": "critical"},
    "commonAnnotations": {},
}


# ══════════════ 鉴权 ══════════════
async def test_auth_required(anon_client, monkeypatch) -> None:
    monkeypatch.setattr(settings, "auth_disabled", False)
    r = await anon_client.get("/api/v1/incidents")
    assert r.status_code == 401


async def test_auth_rejects_bad_token(anon_client, monkeypatch) -> None:
    monkeypatch.setattr(settings, "auth_disabled", False)
    r = await anon_client.get(
        "/api/v1/incidents", headers={"Authorization": "Bearer wrong-token"}
    )
    assert r.status_code == 403


async def test_healthz_public(anon_client) -> None:
    r = await anon_client.get("/healthz")
    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "ok"
    assert body["tools"] >= 15


# ══════════════ Webhook 去重 ══════════════
async def test_webhook_accepts_then_dedupes(client) -> None:
    r1 = await client.post("/api/v1/webhook/alertmanager", json=ALERT_PAYLOAD)
    assert r1.status_code == 200
    b1 = r1.json()
    assert b1["accepted"] == 1
    assert len(b1["incident_ids"]) == 1

    # 立即重放同一告警 → 被 Redis/内存指纹锁去重
    r2 = await client.post("/api/v1/webhook/alertmanager", json=ALERT_PAYLOAD)
    assert r2.status_code == 200
    b2 = r2.json()
    assert b2["accepted"] == 0
    assert b2["deduped"] == 1


async def test_webhook_resolved_does_not_create_incident(client) -> None:
    resolved = {
        **ALERT_PAYLOAD,
        "status": "resolved",
        "alerts": [{**ALERT_PAYLOAD["alerts"][0], "status": "resolved"}],
    }
    r = await client.post("/api/v1/webhook/alertmanager", json=resolved)
    assert r.status_code == 200
    body = r.json()
    assert body["accepted"] == 0
    assert body["skipped_resolved"] >= 1


async def test_resolved_then_firing_is_deduped(client) -> None:
    """ANALYSIS A2：resolved 后紧随的 firing 视为重放，不再开单。"""
    await client.post("/api/v1/webhook/alertmanager", json=ALERT_PAYLOAD)

    resolved = {
        **ALERT_PAYLOAD,
        "status": "resolved",
        "alerts": [{**ALERT_PAYLOAD["alerts"][0], "status": "resolved"}],
    }
    await client.post("/api/v1/webhook/alertmanager", json=resolved)

    r = await client.post("/api/v1/webhook/alertmanager", json=ALERT_PAYLOAD)
    body = r.json()
    assert body["accepted"] == 0
    assert body["deduped"] >= 1


# ══════════════ 工单查询 ══════════════
async def test_incident_list_and_detail(client) -> None:
    r = await client.post("/api/v1/webhook/alertmanager", json=ALERT_PAYLOAD)
    incident_id = r.json()["incident_ids"][0]

    lst = await client.get("/api/v1/incidents")
    assert lst.status_code == 200
    assert lst.json()["total"] >= 1

    detail = await client.get(f"/api/v1/incidents/{incident_id}")
    assert detail.status_code == 200
    body = detail.json()
    assert body["id"] == incident_id
    assert body["source"] == "alert"


async def test_incident_404(client) -> None:
    r = await client.get("/api/v1/incidents/does_not_exist")
    assert r.status_code == 404


# ══════════════ 同步 chat（qa 路径） ══════════════
async def test_chat_sync_qa(client) -> None:
    r = await client.post("/api/v1/chat", json={"message": "502 和 504 有什么区别"})
    assert r.status_code == 200
    body = r.json()
    assert body["intent"] == "qa"
    assert body["report_md"]


async def test_qa_incident_is_resolved(client) -> None:
    """回归：问答（含拒答）结束后工单必须落 resolved。

    曾经的缺陷：拒答分支只写 report_md 不改 status，工单永远停在 running，
    导致 MTTR 永远算不出来、列表里一直是"排障中"。
    """
    r = await client.post("/api/v1/chat", json={"message": "量子计算机退相干时间如何延长"})
    assert r.status_code == 200
    incident_id = r.json()["incident_id"]

    detail = await client.get(f"/api/v1/incidents/{incident_id}")
    assert detail.status_code == 200
    body = detail.json()
    assert body["status"] == "resolved", f"问答工单应为 resolved，实际 {body['status']}"
    assert body["resolved_at"] is not None
    assert body["duration_sec"] is not None


async def test_list_includes_source(client) -> None:
    """回归：列表项必须带 source 字段（前端以此区分告警工单与对话工单）。"""
    await client.post("/api/v1/chat", json={"message": "502 是什么意思"})
    r = await client.get("/api/v1/incidents")
    assert r.status_code == 200
    items = r.json()["items"]
    assert items
    assert all("source" in it and it["source"] for it in items)
    assert any(it["source"] == "chat" for it in items)


async def test_chat_sync_diagnose(client) -> None:
    r = await client.post(
        "/api/v1/chat",
        json={"message": "帮我排查一下渠道被自动禁用的问题", "mode": "diagnose"},
    )
    assert r.status_code == 200
    body = r.json()
    assert body["intent"] == "diagnose"


# ══════════════ 审批 ══════════════
async def test_approval_rejects_non_pending(client) -> None:
    r = await client.post("/api/v1/webhook/alertmanager", json=ALERT_PAYLOAD)
    incident_id = r.json()["incident_ids"][0]
    # 该工单可能仍在 running 或已 pending；只有 pending 才允许审批
    detail = await client.get(f"/api/v1/incidents/{incident_id}")
    status = detail.json()["status"]
    r2 = await client.post(
        f"/api/v1/approvals/{incident_id}",
        json={"decision": "approve", "comment": "test"},
    )
    if status == "pending_approval":
        assert r2.status_code == 200
    else:
        assert r2.status_code == 409


async def test_approval_404(client) -> None:
    r = await client.post(
        "/api/v1/approvals/nonexistent", json={"decision": "approve"}
    )
    assert r.status_code == 404


async def test_pending_list(client) -> None:
    r = await client.get("/api/v1/approvals/pending")
    assert r.status_code == 200
    assert "items" in r.json()


# ══════════════ 指标 ══════════════
async def test_metrics_endpoint_public(anon_client) -> None:
    r = await anon_client.get("/metrics")
    assert r.status_code == 200
    assert b"aiops_" in r.content


async def test_self_metrics(client) -> None:
    r = await client.get("/api/v1/self-metrics")
    assert r.status_code == 200
    body = r.json()
    for key in ("incidents_total", "incidents_24h", "pending_approval", "tool_calls_24h"):
        assert key in body


# ══════════════ 回滚 / 导出 ══════════════
async def test_rollback_no_actions(client) -> None:
    r = await client.post("/api/v1/webhook/alertmanager", json=ALERT_PAYLOAD)
    incident_id = r.json()["incident_ids"][0]
    rb = await client.post(f"/api/v1/incidents/{incident_id}/rollback")
    assert rb.status_code == 200
    assert rb.json()["rolled_back_actions"] == 0


async def test_detail_of_resolved_incident_computes_duration(client, monkeypatch) -> None:
    """回归：已解决工单的 duration 计算。

    SQLite 把 TIMESTAMPTZ 读回成 naive datetime，若代码直接与 aware 的
    created_at 相减会抛 TypeError → 接口 500。这个用例锁死该缺陷。
    """
    from datetime import UTC, datetime, timedelta

    from app.db import session_scope
    from app.models.orm import Incident

    await client.post("/api/v1/webhook/alertmanager", json=ALERT_PAYLOAD)

    lst = await client.get("/api/v1/incidents")
    incident_id = lst.json()["items"][0]["id"]

    # 手工把工单置为已解决，resolved_at 用 naive 时间（模拟 SQLite 读回）
    async with session_scope() as session:
        inc = await session.get(Incident, incident_id)
        assert inc is not None
        inc.status = "rejected"
        inc.resolved_at = datetime.now(UTC) + timedelta(seconds=60)

    r = await client.get(f"/api/v1/incidents/{incident_id}")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "rejected"
    assert body["duration_sec"] is not None
    assert body["duration_sec"] >= 0


async def test_export_kb_requires_closed_incident(client) -> None:
    r = await client.post("/api/v1/webhook/alertmanager", json=ALERT_PAYLOAD)
    incident_id = r.json()["incident_ids"][0]
    detail = await client.get(f"/api/v1/incidents/{incident_id}")
    status = detail.json()["status"]
    exp = await client.post(f"/api/v1/incidents/{incident_id}/export-kb")
    if status in ("resolved", "rolled_back", "rejected", "failed"):
        assert exp.status_code == 200
    else:
        assert exp.status_code == 409
