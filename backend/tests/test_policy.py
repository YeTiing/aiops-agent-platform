"""工具注册表 + Policy Engine 测试（风险分级是本项目核心铁律）。"""

from __future__ import annotations

import pytest

from app.mcp_servers import load_all_tools
from app.mcp_servers.registry import REGISTRY, invoke_tool


def setup_module() -> None:
    load_all_tools()


def test_all_documented_tools_registered() -> None:
    """文档 6.3 列出的工具必须全部存在。"""
    expected = {
        # 通用
        "query_prometheus",
        "probe_network",
        "fetch_container_logs",
        "inspect_host_resources",
        "search_ops_runbook",
        "restart_container",
        # New API 插件
        "newapi_query_channel_errors",
        "newapi_list_healthy_backups",
        "newapi_set_channel_status",
    }
    names = {t.name for t in REGISTRY.all()}
    # newapi_set_channel_status 在实现中被拆成 disable/restore 两个具名工具
    # （因为 L1 摘除与 L2 恢复的风险等级不同，不能共用同一个工具名）
    expected.discard("newapi_set_channel_status")
    expected |= {"newapi_disable_channel", "newapi_restore_channel"}

    missing = expected - names
    assert not missing, f"缺少工具: {missing}"


def test_risk_levels_hardcoded() -> None:
    """风险等级必须由注册表决定，且与设计文档一致。"""
    assert REGISTRY.risk_of("query_prometheus") == "L0"
    assert REGISTRY.risk_of("probe_network") == "L0"
    assert REGISTRY.risk_of("fetch_container_logs") == "L0"
    assert REGISTRY.risk_of("inspect_host_resources") == "L0"
    assert REGISTRY.risk_of("search_ops_runbook") == "L0"
    assert REGISTRY.risk_of("newapi_query_channel_errors") == "L0"
    assert REGISTRY.risk_of("newapi_list_healthy_backups") == "L0"

    assert REGISTRY.risk_of("newapi_disable_channel") == "L1"
    assert REGISTRY.risk_of("newapi_restore_channel") == "L2"
    assert REGISTRY.risk_of("restart_container") == "L2"


def test_l0_tool_definitions_exclude_writes() -> None:
    """暴露给 LLM 的只有 L0，模型无法直接触及写操作。"""
    defs = REGISTRY.l0_definitions()
    names = {d["function"]["name"] for d in defs}
    assert "query_prometheus" in names
    assert "newapi_disable_channel" not in names
    assert "restart_container" not in names


async def test_unknown_tool_is_error() -> None:
    res = await invoke_tool("no_such_tool", {})
    assert res.ok is False
    assert "tool_not_found" in (res.error or "")


async def test_tool_timeout_enforced(monkeypatch) -> None:
    """单工具超时 10s（文档 5.1 L0 权限边界）。"""
    from app.mcp_servers import registry as reg_mod

    async def slow(**_: object) -> dict[str, str]:
        import asyncio

        await asyncio.sleep(5)
        return {"summary": "never"}

    reg_mod.REGISTRY.register(
        reg_mod.ToolSpec(
            name="__slow_test",
            description="test",
            risk_level="L0",
            func=slow,
            timeout=0.2,
        )
    )
    res = await invoke_tool("__slow_test")
    assert res.ok is False
    assert "timeout" in (res.error or "")


# ══════════════════ Policy Engine ══════════════════
async def test_policy_l0_always_auto() -> None:
    from app.agent.policy import decide

    d = await decide("query_prometheus", {"promql": "up"})
    assert d.effective_risk == "L0"
    assert d.allowed_auto is True
    assert d.requires_approval is False


async def test_policy_l2_always_requires_approval() -> None:
    from app.agent.policy import decide

    d = await decide("restart_container", {"service_name": "new-api"})
    assert d.effective_risk == "L2"
    assert d.allowed_auto is False
    assert d.requires_approval is True


async def test_policy_l1_downgraded_without_backup(monkeypatch) -> None:
    """切流铁律：无健康备用渠道时 L1 必须降级为 L2（文档 5.1 强校验）。"""
    from app.agent import policy as policy_mod
    from app.config import settings

    monkeypatch.setattr(settings, "execute_mode", "execute")
    monkeypatch.setattr(settings, "kill_switch", False)

    async def no_backup(model_name: str, exclude_channel_id: int = 0):
        return {"summary": "无备用", "model_name": model_name, "healthy_count": 0, "healthies": []}

    async def snapshot(channel_id: int):
        return {"summary": "snap", "snapshot": {"channel_id": channel_id, "status": 3, "models": ["gpt-4o"], "weight": 10}}

    import app.mcp_servers.newapi_mcp as newapi_mod

    monkeypatch.setattr(newapi_mod, "newapi_list_healthy_backups", no_backup)
    monkeypatch.setattr(newapi_mod, "newapi_get_channel_snapshot", snapshot)

    d = await policy_mod.decide("newapi_disable_channel", {"channel_id": 7})
    assert d.declared_risk == "L1"
    assert d.effective_risk == "L2", "无备用渠道必须降级"
    assert d.requires_approval is True
    assert any("backup" in c.name for c in d.checks)


async def test_policy_l1_allowed_with_backup(monkeypatch) -> None:
    from app.agent import policy as policy_mod
    from app.config import settings

    monkeypatch.setattr(settings, "execute_mode", "execute")
    monkeypatch.setattr(settings, "kill_switch", False)

    async def has_backup(model_name: str, exclude_channel_id: int = 0):
        return {
            "summary": "有备用",
            "model_name": model_name,
            "healthy_count": 2,
            "healthies": [{"channel_id": 9}, {"channel_id": 10}],
        }

    async def snapshot(channel_id: int):
        return {"summary": "snap", "snapshot": {"channel_id": channel_id, "status": 3, "models": ["gpt-4o"], "weight": 10}}

    import app.mcp_servers.newapi_mcp as newapi_mod

    monkeypatch.setattr(newapi_mod, "newapi_list_healthy_backups", has_backup)
    monkeypatch.setattr(newapi_mod, "newapi_get_channel_snapshot", snapshot)

    d = await policy_mod.decide(
        "newapi_disable_channel", {"channel_id": 7, "model_name": "gpt-4o"}
    )
    assert d.effective_risk == "L1"
    assert d.allowed_auto is True
    assert d.requires_approval is False


async def test_policy_plan_mode_blocks_execution(monkeypatch) -> None:
    """AIOPS_EXECUTE_MODE=plan 时 L1 也必须走审批（只出方案）。"""
    from app.agent.policy import decide
    from app.config import settings

    monkeypatch.setattr(settings, "execute_mode", "plan")
    monkeypatch.setattr(settings, "kill_switch", False)

    d = await decide("newapi_disable_channel", {"channel_id": 7, "model_name": "x"})
    assert d.effective_risk == "L2"
    assert any(c.name == "execute_mode" and not c.passed for c in d.checks)


async def test_policy_kill_switch_blocks(monkeypatch) -> None:
    from app.agent.policy import decide
    from app.config import settings

    monkeypatch.setattr(settings, "execute_mode", "execute")
    monkeypatch.setattr(settings, "kill_switch", True)

    d = await decide("newapi_disable_channel", {"channel_id": 7, "model_name": "x"})
    assert d.effective_risk == "L2"
    assert any(c.name == "kill_switch" and not c.passed for c in d.checks)


def test_target_key_stable() -> None:
    from app.agent.policy import target_key_for

    k1 = target_key_for("newapi_disable_channel", {"channel_id": 7})
    k2 = target_key_for("newapi_disable_channel", {"channel_id": 7, "reason": "x"})
    assert k1 == k2 == "disable_channel:7"
