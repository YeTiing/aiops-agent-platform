"""新补齐能力的测试：指标埋点、审计 args、审批超时回收。"""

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
    await drain_background(timeout=30)
    await close_checkpointer()


# ══════════════════ 指标埋点 ══════════════════
async def _call_tool() -> None:
    from app.mcp_servers.registry import invoke_tool

    await invoke_tool("inspect_host_resources", {})


def _sample(reg, name: str, labels: dict[str, str] | None = None) -> float:
    """get_sample_value 要求标签**精确匹配**，少一个就返回 None。

    因此这里按前缀扫描所有匹配的样本求和，避免标签维度写漏导致假阴性。
    """
    total = 0.0
    for metric in reg.collect():
        for s in metric.samples:
            if s.name != name:
                continue
            if labels and not all(s.labels.get(k) == v for k, v in labels.items()):
                continue
            total += float(s.value)
    return total


def _hist_count(reg, name: str, labels: dict[str, str] | None = None) -> float:
    return _sample(reg, f"{name}_count", labels)


async def test_tool_metrics_are_recorded() -> None:
    """工具调用必须真的埋点，否则 Grafana 的工具延迟面板永远空白。"""
    from prometheus_client import REGISTRY as PROM

    before_calls = _sample(PROM, "aiops_tool_calls_total")
    before_cnt = _hist_count(PROM, "aiops_tool_duration_seconds")

    await _call_tool()

    after_calls = _sample(PROM, "aiops_tool_calls_total")
    after_cnt = _hist_count(PROM, "aiops_tool_duration_seconds")

    assert after_calls > before_calls, "TOOL_CALLS 未埋点"
    assert after_cnt > before_cnt, "TOOL_DURATION 未埋点"

    # 标签维度也要齐全（Grafana 按 tool/risk/ok 分组）
    scoped = _sample(PROM, "aiops_tool_calls_total", {"tool": "inspect_host_resources"})
    assert scoped > 0, "埋点缺少 tool 标签"


def test_remediation_metric_exists() -> None:
    """自愈结果指标必须可写（Grafana 自愈成功率依赖）。"""
    from prometheus_client import REGISTRY as PROM

    from app.agent.verifier import _observe_remediation

    before = _sample(PROM, "aiops_remediation_total")
    _observe_remediation("success", "newapi_disable_channel")
    after = _sample(PROM, "aiops_remediation_total")

    assert after > before, "REMEDIATION 未埋点"
    scoped = _sample(PROM, "aiops_remediation_total", {"result": "success"})
    assert scoped > 0


# ══════════════════ 审计 args ══════════════════
async def test_audit_records_tool_args(clean_db) -> None:
    """回归：tool_audit_logs.args_json 必须记录真实参数。

    曾经的缺陷：args_json 恒为空 {}，事后无法回答"当时用什么参数调的"。
    """
    from sqlalchemy import select

    from app.db import session_scope
    from app.models.orm import Incident, ToolAuditLog
    from app.services.audit import record_audit

    async with session_scope() as s:
        s.add(
            Incident(
                id="audit_args_1",
                fingerprint="fp",
                source="alert",
                title="t",
                severity="critical",
                status="running",
                alert_payload={},
            )
        )

    from app.mcp_servers.registry import invoke_tool

    res = await invoke_tool("query_prometheus", {"promql": "up", "range_minutes": 5})
    await record_audit("audit_args_1", 1, res)

    async with session_scope() as s:
        row = (
            await s.execute(
                select(ToolAuditLog).where(ToolAuditLog.incident_id == "audit_args_1")
            )
        ).scalars().first()

    assert row is not None
    assert row.args_json, f"args_json 不应为空，实际 {row.args_json!r}"
    assert row.args_json.get("promql") == "up"


# ══════════════════ 审批超时回收 ══════════════════
async def test_expire_pending_approvals(clean_db, monkeypatch) -> None:
    """回归：L2 审批超时必须自动拒绝（文档 5.1）。

    曾经的缺陷：只定义了 approval_timeout_minutes 常量，没有任何回收逻辑，
    工单会永远停在 pending_approval。
    """
    from datetime import UTC, datetime, timedelta

    from app.db import session_scope
    from app.models.orm import Incident, RemediationAction
    from app.services.approval_sweeper import expire_pending_approvals

    monkeypatch.setattr(settings, "approval_timeout_minutes", 15)

    old = datetime.now(UTC) - timedelta(minutes=30)  # 已超时
    fresh = datetime.now(UTC) - timedelta(minutes=1)  # 未超时

    async with session_scope() as s:
        s.add(
            Incident(
                id="exp_old",
                fingerprint="fp1",
                source="alert",
                title="old",
                severity="critical",
                status="pending_approval",
                alert_payload={},
                created_at=old,
            )
        )
        s.add(
            Incident(
                id="exp_new",
                fingerprint="fp2",
                source="alert",
                title="new",
                severity="critical",
                status="pending_approval",
                alert_payload={},
                created_at=fresh,
            )
        )
        s.add(
            RemediationAction(
                incident_id="exp_old",
                action_type="disable_channel",
                risk_level="L2",
                before_snapshot={},
                approval_status="pending",
            )
        )

    # 只验证 sccanner 的判定逻辑，不真的跑图（图 resume 需要完整状态）
    from sqlalchemy import select

    from app.services import approval_sweeper as sweeper

    calls: list[str] = []

    async def fake_reject(incident_id: str) -> None:
        calls.append(incident_id)

    monkeypatch.setattr(sweeper, "_reject_timeout", fake_reject)

    n = await expire_pending_approvals()
    assert n == 1, f"应只回收超时的那 1 条，实际 {n}"
    assert calls == ["exp_old"], f"不应处理未超时工单，实际 {calls}"

    async with session_scope() as s:
        fresh_inc = await s.get(Incident, "exp_new")
        assert fresh_inc is not None and fresh_inc.status == "pending_approval"


async def test_sweeper_ignores_non_pending(clean_db, monkeypatch) -> None:
    """非待审批状态的工单不能被 sweeper 动。"""
    from datetime import UTC, datetime, timedelta

    from app.db import session_scope
    from app.models.orm import Incident
    from app.services import approval_sweeper as sweeper

    monkeypatch.setattr(settings, "approval_timeout_minutes", 15)

    async with session_scope() as s:
        s.add(
            Incident(
                id="exp_resolved",
                fingerprint="fp3",
                source="alert",
                title="done",
                severity="critical",
                status="resolved",
                alert_payload={},
                created_at=datetime.now(UTC) - timedelta(hours=2),
            )
        )

    calls: list[str] = []

    async def fake_reject(incident_id: str) -> None:
        calls.append(incident_id)

    monkeypatch.setattr(sweeper, "_reject_timeout", fake_reject)
    n = await sweeper.expire_pending_approvals()
    assert n == 0
    assert calls == []
