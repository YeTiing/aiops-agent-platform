"""LLM 容错与工具调用计数的回归测试。

对应本轮修掉的三个缺陷：
1. LLM 单次超时就把整个排障降级成规则模式（网关 5~15s 响应，偶发更久）
2. 同轮并发工具全部拿到同一个 step_no，审计无法区分顺序
3. LLM 超时后无退避重试，抖动期间反复打到同一网关
"""

from __future__ import annotations

import pytest

from app.agent import nodes
from app.config import settings
from app.mcp_servers import load_all_tools


def setup_module() -> None:
    load_all_tools()


# ══════════════════ 1. LLM 容错 ══════════════════
async def test_llm_failures_below_threshold_do_not_degrade(monkeypatch) -> None:
    """连续失败未达阈值时不能降级到规则模式 —— 应继续重试。"""
    calls = {"n": 0}

    async def flaky_chat(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] <= 2:
            from app.agent.llm import LLMError

            raise LLMError("simulated timeout")
        # 第 3 次成功：直接给结论
        from app.agent.llm import LLMResponse

        return LLMResponse(
            content='{"root_cause": "测试根因 [E1]", "confidence": 0.8, "missing": []}',
            tool_calls=[],
            usage={},
            model="stub",
        )

    monkeypatch.setattr(nodes, "chat", flaky_chat)
    monkeypatch.setattr(nodes, "llm_available", lambda: True)
    monkeypatch.setattr(settings, "llm_max_consecutive_failures", 3)
    monkeypatch.setattr(settings, "max_tool_calls", 8)

    state = {
        "incident_id": "llm_flaky",
        "alert_payload": {"alerts": []},
        "query": "测试",
        "evidences": [],
        "tool_calls_used": 0,
    }
    out = await nodes.diagnose_agent_node(state)

    assert calls["n"] == 3, f"应重试到成功，实际调用 {calls['n']} 次"
    assert "测试根因" in (out.get("root_cause") or "")
    assert not out.get("error"), "未达阈值不应记录降级错误"


async def test_llm_failures_reach_threshold_then_degrade(monkeypatch) -> None:
    """连续失败达阈值才降级，并返回规则模式的根因。"""
    from app.agent.llm import LLMError

    calls = {"n": 0}

    async def always_fail(*args, **kwargs):
        calls["n"] += 1
        raise LLMError("persistent timeout")

    monkeypatch.setattr(nodes, "chat", always_fail)
    monkeypatch.setattr(nodes, "llm_available", lambda: True)
    monkeypatch.setattr(settings, "llm_max_consecutive_failures", 3)

    # 退避会用 asyncio.sleep，桩掉避免测试变慢
    async def fast_sleep(_):
        return None

    monkeypatch.setattr(nodes.asyncio, "sleep", fast_sleep)

    state = {
        "incident_id": "llm_dead",
        "alert_payload": {"alerts": [{"labels": {"alertname": "NewAPIChannelAutoDisabled"}}]},
        "query": "测试",
        "evidences": [],
        "tool_calls_used": 0,
    }
    out = await nodes.diagnose_agent_node(state)

    assert calls["n"] == 3, f"应在第 3 次失败后降级，实际 {calls['n']} 次"
    assert out.get("error"), "降级时应记录错误"
    assert out.get("root_cause"), "降级也必须给出兜底根因"


# ══════════════════ 2. 并发工具 step_no 唯一 ══════════════════
async def test_concurrent_tools_get_distinct_step_numbers(clean_db, monkeypatch) -> None:
    """同轮并发的多个工具必须拿到不同的 step_no。

    曾经的缺陷：全部传 used+1，审计里同轮工具无法按顺序区分，
    事后复盘看不出"先查了什么、后查了什么"。
    """
    from sqlalchemy import select

    from app.db import session_scope
    from app.models.orm import Incident, ToolAuditLog

    async with session_scope() as s:
        s.add(
            Incident(
                id="step_test",
                fingerprint="fp",
                source="alert",
                title="t",
                severity="critical",
                status="running",
                alert_payload={},
            )
        )

    tool_calls = [
        {
            "id": f"call_{i}",
            "function": {
                "name": name,
                "arguments": '{"promql": "up"}' if name == "query_prometheus" else "{}",
            },
        }
        for i, name in enumerate(
            ["query_prometheus", "inspect_host_resources", "query_prometheus"]
        )
    ]

    results = await nodes._run_tool_calls(tool_calls, used=0, incident_id="step_test")
    assert len(results) == 3

    async with session_scope() as s:
        rows = (
            await s.execute(
                select(ToolAuditLog)
                .where(ToolAuditLog.incident_id == "step_test")
                .order_by(ToolAuditLog.id)
            )
        ).scalars().all()

    assert len(rows) == 3, f"应写 3 条审计，实际 {len(rows)}"
    steps = [r.step_no for r in rows]
    assert len(set(steps)) == 3, f"step_no 必须互不相同，实际 {steps}"
    assert sorted(steps) == [1, 2, 3], f"step_no 应为 1..3，实际 {steps}"


# ══════════════════ 3. 工具上限强制收口 ══════════════════
async def test_tool_cap_forces_conclusion(monkeypatch) -> None:
    """撞到工具上限时必须强制收敛出结论，不能留空 root_cause。

    曾经的缺陷：直接 break 导致 root_cause 为空 → plan 生成空计划 →
    图走不到 report_node → 工单永久卡在 running。
    """
    from app.agent.llm import LLMResponse

    tool_rounds = {"n": 0}

    async def always_wants_tools(*args, **kwargs):
        tool_rounds["n"] += 1
        return LLMResponse(
            content="",
            tool_calls=[
                {
                    "id": f"c{tool_rounds['n']}",
                    "function": {
                        "name": "query_prometheus",
                        "arguments": '{"promql": "up"}',
                    },
                }
            ],
            usage={},
            model="stub",
        )

    async def wrapup_json(*args, **kwargs):
        return LLMResponse(
            content='{"root_cause": "已达上限，证据显示 X [E1]", "confidence": 0.4, "missing": ["更多数据"]}',
            tool_calls=[],
            usage={},
            model="stub",
        )

    state_input = {
        "incident_id": "cap_test",
        "alert_payload": {"alerts": []},
        "query": "测试",
        "evidences": [],
        "tool_calls_used": 0,
    }

    calls = {"n": 0}

    async def dispatch(*args, **kwargs):
        calls["n"] += 1
        # 前 N 次返回工具调用，收口那次返回 JSON
        if kwargs.get("json_mode"):
            return await wrapup_json()
        if calls["n"] <= 3:
            return await always_wants_tools()
        return await wrapup_json()

    monkeypatch.setattr(nodes, "chat", dispatch)
    monkeypatch.setattr(nodes, "llm_available", lambda: True)
    monkeypatch.setattr(settings, "max_tool_calls", 2)  # 很低的上限
    monkeypatch.setattr(settings, "llm_max_consecutive_failures", 3)

    out = await nodes.diagnose_agent_node(state_input)

    assert out.get("root_cause"), "撞上限后必须给出根因，不能为空"
    assert "上限" in out["root_cause"] or "证据" in out["root_cause"]
    assert out.get("tool_calls_used", 0) >= settings.max_tool_calls


async def test_tool_cap_with_dead_llm_still_concludes(monkeypatch) -> None:
    """撞上限且收口 LLM 也挂了时，用规则兜底也必须出非空根因。"""
    from app.agent.llm import LLMError, LLMResponse

    async def tool_round(*args, **kwargs):
        if kwargs.get("json_mode"):
            raise LLMError("wrap-up also failed")
        return LLMResponse(
            content="",
            tool_calls=[
                {
                    "id": "c1",
                    "function": {"name": "inspect_host_resources", "arguments": "{}"},
                }
            ],
            usage={},
            model="stub",
        )

    monkeypatch.setattr(nodes, "chat", tool_round)
    monkeypatch.setattr(nodes, "llm_available", lambda: True)
    monkeypatch.setattr(settings, "max_tool_calls", 1)
    monkeypatch.setattr(settings, "llm_max_consecutive_failures", 5)

    out = await nodes.diagnose_agent_node(
        {
            "incident_id": "cap_dead",
            "alert_payload": {"alerts": []},
            "query": "测试",
            "evidences": [],
            "tool_calls_used": 0,
        }
    )
    assert out.get("root_cause"), "即使 LLM 全挂，也必须给出兜底根因"
