"""外部审查发现的 7 处缺陷的回归测试。

对应审计报告：
3. _action_to_tool 键错位 → 人工回滚全部匹配不上
4. purge_archive_logs 的 quarantine_dir 未回写快照
5. scan_keys 未实现 + 缓存清理瞄准了错的 Redis
6. 回滚后不释放 L1 冷却锁
7. PG 全文检索对中文不分词
8. 写操作只走直连库，与"只读账号"设计冲突
"""

from __future__ import annotations

import fnmatch

import pytest

from app.mcp_servers import load_all_tools


def setup_module() -> None:
    load_all_tools()


# ══════════════════ #3 回滚工具映射 ══════════════════
def test_action_to_tool_accepts_tool_name() -> None:
    """nodes 写入的是工具名，映射必须能认出它。

    曾经的缺陷：映射表只有语义名（disable_channel），
    而实际写入的是工具名（newapi_disable_channel），
    导致一键回滚永远返回"无可执行的回滚工具"。
    """
    from app.agent.verifier import _action_to_tool

    # 当前实际写入值（工具名）
    assert _action_to_tool("newapi_disable_channel") == "newapi_disable_channel"
    assert _action_to_tool("newapi_restore_channel") == "newapi_restore_channel"
    assert _action_to_tool("purge_archive_logs") == "purge_archive_logs"
    assert _action_to_tool("purge_cache_keys") == "purge_cache_keys"

    # 历史/语义名仍兼容
    assert _action_to_tool("disable_channel") == "newapi_disable_channel"
    assert _action_to_tool("restore_channel") == "newapi_restore_channel"

    assert _action_to_tool("nonsense") is None


async def test_manual_rollback_resolves_action(clean_db, monkeypatch) -> None:
    """端到端：写入 action_type=工具名后，manual_rollback 必须能解析并回滚。"""
    from app.agent import verifier as verifier_mod
    from app.db import session_scope
    from app.models.orm import Incident, RemediationAction

    async with session_scope() as s:
        s.add(
            Incident(
                id="rb_test",
                fingerprint="fp",
                source="alert",
                title="t",
                severity="critical",
                status="executing",
                alert_payload={},
            )
        )
        s.add(
            RemediationAction(
                incident_id="rb_test",
                action_type="newapi_disable_channel",  # ← nodes 实际写入的工具名
                risk_level="L1",
                before_snapshot={
                    "mode": "state",
                    "payload": {"channel_id": 7, "weight": 10, "status": 3},
                },
                approval_status="auto",
            )
        )

    called: list[tuple[str, dict]] = []

    async def fake_rollback(tool_name, args, snapshot):
        called.append((tool_name, snapshot or {}))
        return {"ok": True, "summary": "restored"}

    monkeypatch.setattr(verifier_mod, "rollback_action", fake_rollback)

    res = await verifier_mod.manual_rollback("rb_test")
    assert res["rolled_back_actions"] == 1, f"应回滚 1 个动作，实际 {res}"
    assert not res["errors"], f"不应有错误: {res['errors']}"
    assert called and called[0][0] == "newapi_disable_channel"


# ══════════════════ #6 回滚释放冷却锁 ══════════════════
async def test_rollback_releases_cooldown_lock(clean_db, monkeypatch) -> None:
    """回滚成功后必须释放冷却锁，否则同对象 30 分钟内无法再自动处置。"""
    from app.agent import verifier as verifier_mod
    from app.config import settings
    from app.redis_client import try_acquire_remediate_cooldown

    monkeypatch.setattr(settings, "verify_wait_seconds", 1)

    target_key = "disable_channel:7"
    acquired = await try_acquire_remediate_cooldown(target_key)
    assert acquired is True, "初始应能拿到锁"

    # 复检必然失败（Prometheus 不可达）→ 触发回滚
    async def fake_rollback(tool_name, args, snapshot):
        return {"ok": True, "summary": "restored"}

    monkeypatch.setattr(verifier_mod, "rollback_action", fake_rollback)

    out = await verifier_mod.verify_and_maybe_rollback(
        incident_id="cd_test",
        tool_name="newapi_disable_channel",
        args={"channel_id": 7},
        snapshot={"mode": "state", "payload": {"channel_id": 7}},
        action_id=None,
        payload={},
    )
    assert out["rolled_back"] is True

    # 锁应已释放：能再次获取
    again = await try_acquire_remediate_cooldown(target_key)
    assert again is True, "回滚后冷却锁必须已释放"


# ══════════════════ #5 scan_keys ══════════════════
async def test_memory_backend_scan_keys() -> None:
    """内存后端也要实现 scan_keys（此前完全没有该方法）。"""
    from app.redis_client import MemoryBackend

    kv = MemoryBackend()
    await kv.set("cache:a", "1", 60)
    await kv.set("cache:b", "2", 60)
    await kv.set("other:c", "3", 60)

    keys = await kv.scan_keys("cache:*")
    assert sorted(keys) == ["cache:a", "cache:b"]

    limited = await kv.scan_keys("cache:*", limit=1)
    assert len(limited) == 1

    assert await kv.scan_keys("nope:*") == []
    await kv.close()


def test_scan_keys_glob_semantics() -> None:
    """glob 匹配语义要与 Redis SCAN 对齐（支持 * 与 ?）。"""
    assert fnmatch.fnmatch("cache:model:gpt", "cache:model:*")
    assert fnmatch.fnmatch("cache:a1", "cache:a?")
    assert not fnmatch.fnmatch("other:a", "cache:*")


async def test_purge_cache_keys_refuses_without_biz_redis(monkeypatch) -> None:
    """未配置 NEWAPI_REDIS_URL 时必须显式拒绝，不能去清 AIOps 自己的 Redis。

    曾经的缺陷：清理的是本平台 Redis（存着告警去重锁与冷却锁），
    既对排障无意义，又会误删正在生效的防风暴状态。
    """
    from app.mcp_servers.registry import ToolError, invoke_tool

    monkeypatch.delenv("NEWAPI_REDIS_URL", raising=False)
    res = await invoke_tool("purge_cache_keys", {"pattern": "cache:test:*"})
    assert res.ok is False
    assert "newapi_redis_not_configured" in (res.error or "")


async def test_purge_cache_keys_blocks_bad_prefix(monkeypatch) -> None:
    """前缀白名单仍要生效（防止误删业务 key）。"""
    from app.mcp_servers.registry import invoke_tool

    monkeypatch.setenv("NEWAPI_REDIS_URL", "redis://127.0.0.1:1/0")
    res = await invoke_tool("purge_cache_keys", {"pattern": "user:session:*"})
    assert res.ok is False
    assert "not_allowed" in (res.error or "")


# ══════════════════ #7 中文 2-gram ══════════════════
def test_cjk_bigrams_extraction() -> None:
    from app.rag.retriever import _cjk_bigrams

    grams = _cjk_bigrams("渠道被自动禁用")
    assert grams, "应抽出 2-gram"
    assert "渠道" in grams
    assert "禁用" in grams
    # 去重
    assert len(grams) == len(set(grams))

    # 中英混排：只抽中文段
    mixed = _cjk_bigrams("SSE 连接中断 timeout")
    assert "连接" in mixed
    assert all("\u4e00" <= g[0] <= "\u9fff" for g in mixed)


def test_cjk_bigrams_single_char_segment() -> None:
    from app.rag.retriever import _cjk_bigrams

    assert _cjk_bigrams("键") == ["键"]
    assert _cjk_bigrams("abc") == []


# ══════════════════ #8 写通道 ══════════════════
def test_write_mode_defaults_to_api(monkeypatch) -> None:
    """默认走管理 API，这样 NEWAPI_DB_URL 可以是只读账号。"""
    from app.config import settings
    from app.mcp_servers import newapi_mcp

    monkeypatch.setattr(settings, "newapi_write_mode", "api")
    monkeypatch.setattr(settings, "newapi_api_base", "http://newapi:3000")
    monkeypatch.setattr(settings, "newapi_admin_token", "admin-token")
    assert newapi_mcp._write_model() == "api"


def test_write_mode_falls_back_to_db(monkeypatch) -> None:
    """没配管理 API 时回退直连库（保持可用性），但会打 warning。"""
    from app.config import settings
    from app.mcp_servers import newapi_mcp

    monkeypatch.setattr(settings, "newapi_write_mode", "api")
    monkeypatch.setattr(settings, "newapi_api_base", "")
    monkeypatch.setattr(settings, "newapi_admin_token", "")
    assert newapi_mcp._write_model() == "db"


def test_write_mode_explicit_db(monkeypatch) -> None:
    from app.config import settings
    from app.mcp_servers import newapi_mcp

    monkeypatch.setattr(settings, "newapi_write_mode", "db")
    assert newapi_mcp._write_model() == "db"


# ══════════════════ #4 隔离区快照回写 ══════════════════
async def test_purge_archive_logs_snapshot_captured(clean_db, monkeypatch, tmp_path) -> None:
    """执行 purge_archive_logs 后，quarantine_dir 必须写进 before_snapshot。

    曾经的缺陷：snapshot_tool_for 对该工具返回 None，
    而 quarantine_dir 是执行后才产出的，不回写就导致回滚时
    "隔离区不存在，无法搬回"。
    """
    import os
    import time

    from sqlalchemy import select

    from app.agent import nodes
    from app.config import settings
    from app.db import session_scope
    from app.models.orm import Incident, RemediationAction

    monkeypatch.setattr(settings, "execute_mode", "execute")
    monkeypatch.setattr(settings, "kill_switch", False)
    monkeypatch.setenv("AIOPS_LOG_PURGE_ROOT", str(tmp_path))

    # 造两个 40 天前的日志
    old = time.time() - 40 * 86400
    for name in ("a.log", "b.log"):
        p = tmp_path / name
        p.write_text("x" * 100)
        os.utime(p, (old, old))

    async with session_scope() as s:
        s.add(
            Incident(
                id="purge_test",
                fingerprint="fp",
                source="alert",
                title="t",
                severity="warning",
                status="running",
                alert_payload={},
            )
        )

    state = {
        "incident_id": "purge_test",
        "remediation_plan": {
            "need_change": True,
            "action": {
                "tool": "purge_archive_logs",
                "args": {"path": str(tmp_path), "older_than_days": 30, "max_files": 10},
                "risk_level": "L1",
            },
        },
        "snapshot": None,
        "verify_result": {},
    }
    await nodes._execute_plan(state, approved_by=None)

    async with session_scope() as s:
        row = (
            await s.execute(
                select(RemediationAction).where(
                    RemediationAction.incident_id == "purge_test"
                )
            )
        ).scalars().first()

    assert row is not None
    snap = row.before_snapshot or {}
    payload = snap.get("payload", snap)
    assert payload.get("quarantine_dir"), f"quarantine_dir 未回写快照: {snap}"
    assert os.path.isdir(payload["quarantine_dir"])


# ══════════════════ 无快照时拒绝盲回滚 ══════════════════
async def test_rollback_refuses_without_original_status(monkeypatch) -> None:
    """没有执行前快照时必须拒绝回滚，而不是把渠道盲置为启用。

    场景：业务库不可达 → snapshot_tool 返回 ok=False → plan 里没有 snapshot。
    此时若强行"回滚"到 status=1，会把一个**本来就是人工禁用**的渠道
    误启用，属于改变生产状态的高危误操作。
    """
    from app.agent import verifier as verifier_mod

    called: list[str] = []

    async def fake_invoke(name, args=None, **kw):
        called.append(name)
        from app.mcp_servers.registry import ToolResult

        return ToolResult(
            tool_name=name,
            risk_level="L2",
            ok=True,
            data={"applied": True},
            summary="restored",
            duration_ms=1,
        )

    monkeypatch.setattr(verifier_mod, "invoke_tool", fake_invoke)

    res = await verifier_mod.rollback_action(
        "newapi_disable_channel",
        {"channel_id": 7},
        {"mode": "state", "payload": {"channel_id": 7}},  # 缺 status
    )
    assert res["ok"] is False
    assert "缺少执行前快照" in res["error"]
    assert not called, "无快照时不应真的去调恢复接口"


async def test_rollback_proceeds_with_snapshot(monkeypatch) -> None:
    """有完整快照时正常回滚。"""
    from app.agent import verifier as verifier_mod

    called: list[tuple[str, dict]] = []

    async def fake_invoke(name, args=None, **kw):
        called.append((name, args or {}))
        from app.mcp_servers.registry import ToolResult

        return ToolResult(
            tool_name=name,
            risk_level="L2",
            ok=True,
            data={"applied": True},
            summary="restored",
            duration_ms=1,
        )

    monkeypatch.setattr(verifier_mod, "invoke_tool", fake_invoke)

    res = await verifier_mod.rollback_action(
        "newapi_disable_channel",
        {"channel_id": 7},
        {"mode": "state", "payload": {"channel_id": 7, "status": 3, "weight": 10}},
    )
    assert res["ok"] is True
    assert called and called[0][0] == "newapi_restore_channel"
    assert called[0][1].get("weight") == 10
