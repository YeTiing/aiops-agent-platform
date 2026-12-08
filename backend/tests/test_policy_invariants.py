"""策略铁律回归测试：每个"绝不允许发生"的场景各一条。

这些用例对应 ANALYSIS 里的高危项（A1/A3）、以及开发过程中发现的两个真实缺陷：
1. _ACTION_CHECKS 键错配导致切流铁律被整体跳过
2. reversible 动作被误判为 destructive 而永久降级
"""

from __future__ import annotations

import pytest

from app.agent.policy import decide, snapshot_tool_for, target_key_for
from app.config import settings
from app.mcp_servers import load_all_tools


def setup_module() -> None:
    load_all_tools()


@pytest.fixture
def exec_mode(monkeypatch):
    monkeypatch.setattr(settings, "execute_mode", "execute")
    monkeypatch.setattr(settings, "kill_switch", False)
    yield


@pytest.fixture
def stub_newapi(monkeypatch):
    """替换 New API 只读查询，避免测试依赖真实数据库。"""
    import app.mcp_servers.newapi_mcp as nm

    state = {"healthy": 2, "models": ["gpt-4o"], "status": 3, "weight": 10}

    async def list_backups(model_name: str, exclude_channel_id: int = 0):
        n = state["healthy"]
        return {
            "summary": f"{n} backups",
            "model_name": model_name,
            "healthy_count": n,
            "healthies": [{"channel_id": 100 + i} for i in range(n)],
        }

    async def snapshot(channel_id: int):
        return {
            "summary": "snap",
            "snapshot": {
                "channel_id": channel_id,
                "status": state["status"],
                "models": state["models"],
                "weight": state["weight"],
            },
        }

    monkeypatch.setattr(nm, "newapi_list_healthy_backups", list_backups)
    monkeypatch.setattr(nm, "newapi_get_channel_snapshot", snapshot)
    monkeypatch.setattr(nm, "newapi_query_channel_errors", lambda **_: None, raising=False)

    # policy.py 内部是按属性查找的，需要同时替换 policy 模块看到的引用
    import app.agent.policy as pm

    monkeypatch.setattr(pm, "_ACTION_CHECKS", dict(pm._ACTION_CHECKS))
    yield state


# ══════════════ 铁律 1：无备用渠道禁止自动摘除 ══════════════
async def test_no_backup_forces_manual_approval(exec_mode, stub_newapi) -> None:
    stub_newapi["healthy"] = 0
    d = await decide("newapi_disable_channel", {"channel_id": 7, "model_name": "gpt-4o"})
    assert d.effective_risk == "L2"
    assert d.allowed_auto is False
    assert d.requires_approval is True
    names = {c.name for c in d.checks}
    assert "backup:gpt-4o" in names
    assert "backup_total" in names
    assert any(c.name == "backup:gpt-4o" and not c.passed for c in d.checks)


# ══════════════ 铁律 2：有备用才允许 L1 自动 ══════════════
async def test_backup_present_allows_l1(exec_mode, stub_newapi) -> None:
    stub_newapi["healthy"] = 2
    d = await decide("newapi_disable_channel", {"channel_id": 7, "model_name": "gpt-4o"})
    assert d.effective_risk == "L1"
    assert d.allowed_auto is True
    assert d.requires_approval is False


# ══════════════ 铁律 3：无法确定模型时视为不安全 ══════════════
async def test_unknown_model_forces_manual(exec_mode, stub_newapi) -> None:
    stub_newapi["models"] = []  # 渠道没配 models
    d = await decide("newapi_disable_channel", {"channel_id": 7})
    assert d.effective_risk == "L2", "无法证明有备用渠道时必须人工审批"
    assert any(c.name == "model_known" and not c.passed for c in d.checks)


# ══════════════ 铁律 4：reversible 动作不被 destructive 校验误伤 ══════════════
async def test_reversible_not_treated_as_destructive(exec_mode, stub_newapi) -> None:
    stub_newapi["healthy"] = 1
    d = await decide("newapi_disable_channel", {"channel_id": 7, "model_name": "gpt-4o"})
    assert d.effective_risk == "L1"
    assert not any(c.name == "semantics" for c in d.checks), (
        "reversible 动作不应触发 destructive 校验（会导致 L1 永久降级）"
    )


# ══════════════ 铁律 5：destructive 动作必须证明可回滚 ══════════════
async def test_destructive_requires_quarantine(exec_mode) -> None:
    d = await decide("purge_archive_logs", {"path": "/var/log/app"})
    assert d.effective_risk in ("L1", "L2")
    names = {c.name for c in d.checks}
    assert "quarantine_mode" in names
    assert any(c.name == "quarantine_mode" and c.passed for c in d.checks)


# ══════════════ 铁律 6：恢复渠道永远走审批 ══════════════
async def test_restore_channel_always_manual(exec_mode, stub_newapi) -> None:
    d = await decide("newapi_restore_channel", {"channel_id": 7})
    assert d.effective_risk == "L2"
    assert d.requires_approval is True
    assert any(c.name == "always_manual" and not c.passed for c in d.checks)


# ══════════════ 铁律 7：重启容器白名单 ══════════════
async def test_restart_requires_approval(exec_mode) -> None:
    d = await decide("restart_container", {"service_name": "new-api"})
    assert d.effective_risk == "L2"
    assert any(c.name == "high_risk" for c in d.checks)


async def test_restart_whitelist_checked(exec_mode, monkeypatch) -> None:
    monkeypatch.setenv("AIOPS_RESTARTABLE_SERVICES", "new-api")
    d = await decide("restart_container", {"service_name": "not-allowed-svc"})
    assert any(c.name == "whitelist" and not c.passed for c in d.checks)


# ══════════════ 铁律 8：plan 模式与 kill switch 双重闸门 ══════════════
async def test_plan_mode_blocks_all_writes(monkeypatch, stub_newapi) -> None:
    monkeypatch.setattr(settings, "execute_mode", "plan")
    monkeypatch.setattr(settings, "kill_switch", False)
    stub_newapi["healthy"] = 5

    d = await decide("newapi_disable_channel", {"channel_id": 7, "model_name": "gpt-4o"})
    assert d.effective_risk == "L2"
    assert any(c.name == "execute_mode" and not c.passed for c in d.checks)


async def test_kill_switch_blocks_all_writes(monkeypatch, stub_newapi) -> None:
    monkeypatch.setattr(settings, "execute_mode", "execute")
    monkeypatch.setattr(settings, "kill_switch", True)
    stub_newapi["healthy"] = 5

    d = await decide("newapi_disable_channel", {"channel_id": 7, "model_name": "gpt-4o"})
    assert d.effective_risk == "L2"
    assert any(c.name == "kill_switch" and not c.passed for c in d.checks)


# ══════════════ 铁律 9：未注册工具按最高风险处理 ══════════════
async def test_unknown_tool_treated_as_l2() -> None:
    d = await decide("evil_tool", {"cmd": "rm -rf /"})
    assert d.effective_risk == "L2"
    assert d.requires_approval is True
    assert d.allowed_auto is False


# ══════════════ 铁律 10：冷却锁 target_key 一致性 ══════════════
def test_target_key_ignores_extra_args() -> None:
    a = target_key_for("newapi_disable_channel", {"channel_id": 3, "reason": "x"})
    b = target_key_for("newapi_disable_channel", {"channel_id": 3})
    assert a == b


def test_target_key_differs_by_action() -> None:
    a = target_key_for("newapi_disable_channel", {"channel_id": 3})
    b = target_key_for("newapi_restore_channel", {"channel_id": 3})
    assert a != b


# ══════════════ 铁律 11：快照工具映射 ══════════════
def test_snapshot_tool_mapping() -> None:
    assert snapshot_tool_for("newapi_disable_channel") == "newapi_get_channel_snapshot"
    assert snapshot_tool_for("newapi_restore_channel") == "newapi_get_channel_snapshot"
    assert snapshot_tool_for("purge_archive_logs") is None
