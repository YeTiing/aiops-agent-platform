"""LangGraph 全链路测试（dev 规则模式，不调 LLM / 不连 Prometheus）。

覆盖：
- 纯问答路径（qa）
- 告警诊断路径（diagnose → plan → report / interrupt）
- plan 模式不真执行
- L2 interrupt 挂起 + 跨调用 resume（ANALYSIS B2 核心）
- 审批批准后执行 + 复检 + 落库

注意：所有用例都通过 graph_ready fixture 保证 checkpointer 被关闭，
否则 aiosqlite 的非守护线程会让 pytest 退出时挂死。
"""

from __future__ import annotations

import pytest

from app.config import settings
from app.mcp_servers import load_all_tools


def setup_module() -> None:
    load_all_tools()


def _alert(channel_id: int = 7, model: str = "gpt-4o") -> dict:
    return {
        "version": "4",
        "status": "firing",
        "alerts": [
            {
                "status": "firing",
                "labels": {
                    "alertname": "NewAPIChannelAutoDisabled",
                    "severity": "critical",
                    "layer": "business",
                    "channel_id": str(channel_id),
                    "channel_name": "openai-main",
                    "model": model,
                },
                "annotations": {
                    "summary": f"渠道 {channel_id} 被自动禁用",
                    "description": "channel status == 3",
                },
                "fingerprint": "fp_test_001",
            }
        ],
        "groupLabels": {"alertname": "NewAPIChannelAutoDisabled"},
        "commonLabels": {"severity": "critical"},
        "commonAnnotations": {},
    }


async def _make_incident(incident_id: str, payload: dict, title: str) -> None:
    from app.db import session_scope
    from app.models.orm import Incident

    async with session_scope() as session:
        session.add(
            Incident(
                id=incident_id,
                fingerprint="fp_" + incident_id,
                source="alert",
                title=title,
                severity="critical",
                status="running",
                alert_payload=payload,
            )
        )


async def _run(incident_id: str, payload: dict, query: str) -> dict:
    from app.agent.graph import get_graph, graph_config

    return await get_graph().ainvoke(
        {
            "incident_id": incident_id,
            "source": "alert" if payload.get("alerts") else "chat",
            "alert_payload": payload,
            "query": query,
            "evidences": [],
            "tool_calls_used": 0,
            "approval_status": "auto",
        },
        config=graph_config(incident_id),
    )


# ══════════════ 纯问答 ══════════════
async def test_qa_path(clean_db, graph_ready) -> None:
    incident_id = "test_qa_1"
    await _make_incident(incident_id, {"alerts": []}, "什么是 502")

    final = await _run(incident_id, {"alerts": []}, "502 和 504 有什么区别")

    assert final.get("intent") == "qa"
    assert final.get("final_report"), "问答必须产出答案"


async def test_qa_rejects_when_kb_empty(clean_db, graph_ready) -> None:
    """知识库为空时必须显式拒答，而不是编造（文档 7 节）。"""
    incident_id = "test_qa_empty"
    await _make_incident(incident_id, {"alerts": []}, "量子计算")

    final = await _run(incident_id, {"alerts": []}, "量子计算机退相干时间")
    assert final.get("intent") == "qa"
    report = final.get("final_report") or ""
    assert "知识库" in report or "没有" in report


# ══════════════ 告警诊断（plan 模式 → 降级 L2 并挂起） ══════════════
async def test_diagnose_plan_mode_suspends(clean_db, graph_ready, monkeypatch) -> None:
    monkeypatch.setattr(settings, "execute_mode", "plan")
    monkeypatch.setattr(settings, "kill_switch", False)

    incident_id = "test_diag_plan"
    payload = _alert()
    await _make_incident(incident_id, payload, "渠道 7 被自动禁用")

    final = await _run(incident_id, payload, "渠道 7 被自动禁用")

    assert final.get("intent") == "diagnose"
    assert final.get("root_cause"), "必须给出根因"

    plan = final.get("remediation_plan") or {}
    if plan.get("need_change"):
        action = plan.get("action") or {}
        policy = action.get("policy") or {}
        # plan 模式：L1 被降级为 L2 → 必须挂起等审批
        assert policy.get("effective_risk") == "L2"
        assert policy.get("requires_approval") is True
        assert final.get("approval_status") == "pending"
    else:
        # 无动作时必须产出报告
        assert final.get("final_report")


# ══════════════ 无备用渠道 → 强制 L2 ══════════════
async def test_no_backup_suspends_for_approval(clean_db, graph_ready, monkeypatch) -> None:
    """切流铁律的端到端验证：无备用渠道必须挂起审批，不能自动摘除。"""
    monkeypatch.setattr(settings, "execute_mode", "execute")
    monkeypatch.setattr(settings, "kill_switch", False)

    # 让 New API 查询返回"无备用"
    import app.mcp_servers.newapi_mcp as nm

    async def no_backup(model_name: str, exclude_channel_id: int = 0):
        return {"summary": "0 backups", "model_name": model_name, "healthy_count": 0, "healthies": []}

    async def snapshot(channel_id: int):
        return {
            "summary": "snap",
            "snapshot": {
                "channel_id": channel_id,
                "status": 3,
                "models": ["gpt-4o"],
                "weight": 10,
            },
        }

    monkeypatch.setattr(nm, "newapi_list_healthy_backups", no_backup)
    monkeypatch.setattr(nm, "newapi_get_channel_snapshot", snapshot)

    incident_id = "test_diag_nobackup"
    payload = _alert()
    await _make_incident(incident_id, payload, "无备用渠道")

    final = await _run(incident_id, payload, "无备用渠道")

    plan = final.get("remediation_plan") or {}
    if plan.get("need_change"):
        action = plan.get("action") or {}
        policy = action.get("policy") or {}
        assert policy.get("effective_risk") == "L2"
        assert final.get("approval_status") == "pending"
        assert "__interrupt__" in final or final.get("approval_status") == "pending"

    from app.db import session_scope
    from app.models.orm import Incident

    async with session_scope() as s:
        inc = await s.get(Incident, incident_id)
        if plan.get("need_change"):
            assert inc is not None and inc.status == "pending_approval"


# ══════════════ L2 interrupt + 跨调用 resume（核心） ══════════════
async def test_l2_interrupt_then_resume_reject(clean_db, graph_ready, monkeypatch) -> None:
    """审批是另一个请求：用 thread_id=incident_id + Command(resume=...) 恢复。

    专门验证 ANALYSIS B2 —— 跨调用恢复依赖固定 thread_id。
    """
    from langgraph.types import Command

    from app.agent import policy as policy_mod
    from app.agent.graph import get_graph, graph_config
    from app.db import session_scope
    from app.models.orm import Incident

    monkeypatch.setattr(settings, "execute_mode", "execute")
    monkeypatch.setattr(settings, "kill_switch", False)

    async def force_l2(tool_name: str, args: dict):
        from app.agent.policy import PolicyDecision, PreCheckItem

        return PolicyDecision(
            tool_name=tool_name,
            declared_risk="L1",
            effective_risk="L2",
            allowed_auto=False,
            requires_approval=True,
            reasons=["测试强制 L2"],
            checks=[PreCheckItem("test", False, "强制降级")],
        )

    monkeypatch.setattr(policy_mod, "decide", force_l2)

    incident_id = "test_l2_reject"
    payload = _alert()
    await _make_incident(incident_id, payload, "L2 审批验证")

    graph = get_graph()
    cfg = graph_config(incident_id)

    first = await _run(incident_id, payload, "L2 审批验证")
    assert first.get("approval_status") == "pending" or "__interrupt__" in first

    async with session_scope() as s:
        inc = await s.get(Incident, incident_id)
        assert inc is not None
        assert inc.status == "pending_approval", f"应为 pending_approval，实际 {inc.status}"

    # 另一个"请求"恢复：拒绝
    resumed = await graph.ainvoke(
        Command(resume={"decision": "reject", "approver": "tester", "comment": "测试拒绝"}),
        config=cfg,
    )
    assert resumed.get("approval_status") == "rejected"
    assert resumed.get("final_report"), "拒绝后仍要产出排障报告"

    async with session_scope() as s:
        inc = await s.get(Incident, incident_id)
        assert inc is not None
        assert inc.status == "rejected"


# ══════════════ 审批批准 → 执行 → 复检 → 回滚 ══════════════
async def test_l2_approve_executes_and_verifies(clean_db, graph_ready, monkeypatch) -> None:
    from langgraph.types import Command
    from sqlalchemy import select

    from app.agent import policy as policy_mod
    from app.agent.graph import get_graph, graph_config
    from app.db import session_scope
    from app.models.orm import Incident, RemediationAction

    monkeypatch.setattr(settings, "execute_mode", "execute")
    monkeypatch.setattr(settings, "kill_switch", False)
    monkeypatch.setattr(settings, "verify_wait_seconds", 5)

    async def force_l2(tool_name: str, args: dict):
        from app.agent.policy import PolicyDecision, PreCheckItem

        return PolicyDecision(
            tool_name=tool_name,
            declared_risk="L1",
            effective_risk="L2",
            allowed_auto=False,
            requires_approval=True,
            reasons=["测试强制 L2"],
            checks=[PreCheckItem("test", False, "强制降级")],
        )

    monkeypatch.setattr(policy_mod, "decide", force_l2)

    # 让渠道写操作走假实现，避免依赖真实 New API 库
    import app.mcp_servers.newapi_mcp as nm

    async def fake_disable(channel_id: int, reason: str = "", model_name: str | None = None):
        return {
            "summary": f"channel {channel_id} disabled (fake)",
            "channel_id": channel_id,
            "status": 2,
            "applied": True,
        }

    async def fake_snapshot(channel_id: int):
        return {
            "summary": "snap",
            "snapshot": {
                "channel_id": channel_id,
                "status": 3,
                "models": ["gpt-4o"],
                "weight": 10,
            },
        }

    monkeypatch.setattr(nm, "newapi_get_channel_snapshot", fake_snapshot)

    async def fake_restore(channel_id: int, weight: int | None = None):
        return {
            "summary": f"channel {channel_id} restored (fake)",
            "channel_id": channel_id,
            "status": 1,
            "applied": True,
        }

    # 通过注册表的 func 替换，确保 invoke_tool 用的是假实现
    from app.mcp_servers.registry import REGISTRY

    original = REGISTRY.get("newapi_disable_channel")
    assert original is not None
    monkeypatch.setattr(original, "func", fake_disable)

    restore_spec = REGISTRY.get("newapi_restore_channel")
    assert restore_spec is not None
    monkeypatch.setattr(restore_spec, "func", fake_restore)

    # 快照也必须走假实现：plan 阶段调的是注册表里的 func，
    # 只 patch 模块属性不会生效 —— 那样 plan 拿到失败快照、没有 status，
    # 回滚会被安全保护拒绝（"原始状态未知"）。
    snap_spec = REGISTRY.get("newapi_get_channel_snapshot")
    assert snap_spec is not None
    monkeypatch.setattr(snap_spec, "func", fake_snapshot)

    incident_id = "test_l2_approve"
    payload = _alert()
    await _make_incident(incident_id, payload, "批准执行验证")

    graph = get_graph()
    cfg = graph_config(incident_id)

    await _run(incident_id, payload, "批准执行验证")

    resumed = await graph.ainvoke(
        Command(resume={"decision": "approve", "approver": "tester"}),
        config=cfg,
    )
    assert resumed.get("approval_status") == "approved"

    verify = resumed.get("verify_result") or {}
    assert verify.get("executed") is True, f"应已执行: {verify}"

    # Prometheus 不可达 → 复检无法确认 → 必须自动回滚（安全优先）
    assert verify.get("passed") is False
    assert verify.get("rolled_back") is True

    async with session_scope() as session:
        rows = (
            await session.execute(
                select(RemediationAction).where(RemediationAction.incident_id == incident_id)
            )
        ).scalars().all()
        assert len(rows) == 1, "必须落一条变更记录"
        assert rows[0].rolled_back is True
        assert rows[0].approver == "tester"

        inc = await session.get(Incident, incident_id)
        assert inc is not None
        assert inc.status == "rolled_back"
