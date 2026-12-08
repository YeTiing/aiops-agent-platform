"""复检 + 自动回滚（文档 5.2）。

流程：
  [1] Pre-Check 已在 policy 完成
  [2] 快照已在 plan 阶段落库
  [3] 执行（nodes._execute_plan）
  [4] 等待 30~60s 冷却 → 重新查 Prometheus + 探活
  [5] 指标恢复 → 标记已自愈；未恢复或恶化 → 按快照自动回滚 + 高优先级人工告警

回滚动作映射：
  disable_channel  → newapi_restore_channel（按快照的 weight 恢复）
  purge_archive_logs → 从 quarantine_dir 搬回
  purge_cache_keys   → 用 dump 存档写回
"""

from __future__ import annotations

import asyncio
import logging
import os
import shutil
from typing import Any

from app.config import settings
from app.mcp_servers.registry import invoke_tool
from app.services.audit import (
    mark_action_rollback,
    mark_action_verified,
    record_action,
    record_audit,
)

log = logging.getLogger(__name__)

# 动作 → (复检 PromQL 模板, 判据方向)
# healthier="down" 表示数值下降算恢复（如流式异常率、状态码 3 的数量）

VERIFY_QUERIES: dict[str, list[dict[str, Any]]] = {
    "newapi_disable_channel": [
        {
            "name": "channel_status",
            "promql": 'newapi_channel_status{{channel_id="{channel_id}"}}',
            "healthy": lambda v: v is not None and v != 3,
            "desc": "渠道状态不再是 3=自动禁用",
        },
        {
            "name": "stream_abnormal_rate",
            "promql": 'newapi_stream_abnormal_rate{{channel_id="{channel_id}"}}',
            "healthy": lambda v: v is None or v < 0.15,
            "desc": "流式异常率低于 15%",
        },
    ],
    "newapi_test_channel": [
        {
            "name": "channel_status",
            "promql": 'newapi_channel_status{{channel_id="{channel_id}"}}',
            "healthy": lambda v: v is not None and v == 1,
            "desc": "渠道恢复为启用",
        }
    ],
    "purge_archive_logs": [
        {
            "name": "disk_used_pct",
            "promql": "(1 - node_filesystem_avail_bytes{{mountpoint=\"{mountpoint}\"}} / node_filesystem_size_bytes{{mountpoint=\"{mountpoint}\"}}) * 100",
            "healthy": lambda v: v is None or v < 85,
            "desc": "磁盘使用率降到 85% 以下",
        }
    ],
    "restart_container": [
        {
            "name": "probe_success",
            "promql": 'probe_success{{instance=~".*"}}',
            "healthy": lambda v: v is None or v > 0,
            "desc": "探活恢复",
        }
    ],
}


async def _query_scalar(promql: str) -> float | None:
    res = await invoke_tool("query_prometheus", {"promql": promql})
    if not res.ok or not isinstance(res.data, dict):
        return None
    series = res.data.get("series") or []
    if not series:
        return None
    return series[0].get("latest")


async def verify_and_maybe_rollback(
    *,
    incident_id: str,
    tool_name: str,
    args: dict[str, Any],
    snapshot: dict[str, Any] | None,
    action_id: int | None,
    payload: dict[str, Any],
) -> dict[str, Any]:
    wait_s = max(5, min(settings.verify_wait_seconds, 180))
    log.info("incident %s: verify after %ss cooldown", incident_id, wait_s)
    await asyncio.sleep(wait_s)

    checks_cfg = VERIFY_QUERIES.get(tool_name) or []
    fmt_args = {
        **args,
        "mountpoint": args.get("path") or "/var/log",
    }

    checks: list[dict[str, Any]] = []
    all_healthy = True
    for cfg in checks_cfg:
        try:
            promql = cfg["promql"].format(**fmt_args)
        except (KeyError, IndexError):
            promql = cfg["promql"]
        value = await _query_scalar(promql)
        healthy = bool(cfg["healthy"](value))
        all_healthy = all_healthy and healthy
        checks.append(
            {
                "name": cfg["name"],
                "promql": promql,
                "value": value,
                "healthy": healthy,
                "desc": cfg["desc"],
            }
        )

    # 无预设判据时：用探活兜底
    if not checks_cfg:
        value = await _query_scalar('probe_success{instance=~".*"}')
        all_healthy = value is None or value > 0
        checks.append(
            {
                "name": "probe_success",
                "promql": 'probe_success{instance=~".*"}',
                "value": value,
                "healthy": all_healthy,
                "desc": "探活正常",
            }
        )

    detail = {"checks": checks, "wait_seconds": wait_s}
    await mark_action_verified(incident_id, action_id, all_healthy, detail)

    if all_healthy:
        log.info("incident %s: verify passed", incident_id)
        _observe_remediation("success", tool_name)
        return {
            "executed": True,
            "passed": True,
            "rolled_back": False,
            "detail": detail,
        }

    log.warning("incident %s: verify failed, rolling back", incident_id)
    rollback = await rollback_action(tool_name, args, snapshot)
    await mark_action_rollback(incident_id, action_id, rollback.get("error"))
    _observe_remediation("rollback", tool_name)

    # 回滚成功后必须释放 L1 冷却锁：
    # 冷却锁的目的是防止"同一对象反复自动处置"造成震荡，
    # 但那次处置已经被撤销了，若还占着锁，接下来 30 分钟内同对象再告警
    # 就无法自动处置（明明什么都没做也要等半小时）——这不是防震荡，是失效。
    if rollback.get("ok"):
        try:
            from app.agent.policy import target_key_for
            from app.redis_client import release_remediate_cooldown

            await release_remediate_cooldown(target_key_for(tool_name, args))
            log.info("incident %s: released cooldown lock after rollback", incident_id)
        except Exception as exc:  # noqa: BLE001 - 释放失败不影响回滚结论
            log.warning("release cooldown failed for %s: %s", incident_id, exc)

    return {
        "executed": True,
        "passed": False,
        "rolled_back": bool(rollback.get("ok")),
        "rollback": rollback,
        "detail": detail,
    }


def _observe_remediation(result: str, tool_name: str) -> None:
    """埋点：自愈结果分布。Grafana「自愈成功率」与告警 AIOpsRemediationFailureRate 依赖它。"""
    try:
        from app.api.metrics import REMEDIATION
        from app.mcp_servers.registry import REGISTRY

        spec = REGISTRY.get(tool_name)
        REMEDIATION.labels(result=result, risk=spec.risk_level if spec else "unknown").inc()
    except Exception:  # noqa: BLE001
        pass


# ══════════════════ 回滚 ══════════════════
async def rollback_action(
    tool_name: str, args: dict[str, Any], snapshot: dict[str, Any] | None
) -> dict[str, Any]:
    snap = (snapshot or {}).get("payload") or snapshot or {}

    if tool_name in ("newapi_disable_channel", "newapi_test_channel"):
        channel_id = int(snap.get("channel_id") or args.get("channel_id") or 0)
        if not channel_id:
            return {"ok": False, "error": "快照缺少 channel_id，无法回滚"}
        weight = snap.get("weight")
        # 关键：如果执行前没拿到快照（如业务库不可达），我们并不知道原始
        # status/weight 是什么。此时把渠道强制置 1 可能是错的（原本就是人工禁用的
        # 渠道会被误启用）。宁可报错让人处理，也不能假装回滚成功。
        if snap.get("status") is None:
            return {
                "ok": False,
                "error": (
                    "缺少执行前快照（原始 status 未知），拒绝盲目恢复为启用。"
                    "请人工确认该渠道应处的状态。"
                ),
                "channel_id": channel_id,
            }
        res = await invoke_tool(
            "newapi_restore_channel",
            {"channel_id": channel_id, **({"weight": weight} if weight is not None else {})},
        )
        return {"ok": res.ok, "error": res.error, "summary": res.summary}

    if tool_name == "purge_archive_logs":
        quarantine = snap.get("quarantine_dir") or args.get("quarantine_dir")
        target_dir = args.get("path")
        if not (quarantine and target_dir and os.path.isdir(quarantine)):
            return {"ok": False, "error": "隔离区不存在，无法搬回"}
        restored = 0
        for name in os.listdir(quarantine):
            src = os.path.join(quarantine, name)
            dst = os.path.join(target_dir, name)
            try:
                shutil.move(src, dst)
                restored += 1
            except OSError as exc:
                log.warning("restore %s failed: %s", src, exc)
        return {"ok": restored > 0, "restored": restored}

    if tool_name == "purge_cache_keys":
        # 用执行后回写的 dump 存档逐条写回业务 Redis
        dump = (snapshot or {}).get("payload", {}).get("dump") if isinstance(snapshot, dict) else None
        if not dump and isinstance(snapshot, dict):
            dump = snapshot.get("dump")
        if not dump:
            return {
                "ok": False,
                "error": "缺少 dump 存档，无法恢复被清理的 Key",
            }
        import os

        from app.redis_client import RedisBackend

        biz_url = os.getenv("NEWAPI_REDIS_URL", "").strip()
        if not biz_url:
            return {"ok": False, "error": "NEWAPI_REDIS_URL 未配置，无法写回业务 Redis"}

        kv = RedisBackend(biz_url)
        restored = 0
        try:
            for item in dump:
                key = item.get("key")
                val = item.get("value")
                if not key or val is None:
                    continue
                # 原 TTL 未记录，回写时给一个保守值（24h），避免永久驻留
                await kv.set(key, str(val), 86400)
                restored += 1
        finally:
            await kv.close()
        return {"ok": restored > 0, "restored": restored}

    return {"ok": False, "error": f"动作 {tool_name} 未定义回滚实现"}


async def manual_rollback(incident_id: str) -> dict[str, Any]:
    """人工一键回滚（POST /api/v1/incidents/{id}/rollback）。按最近的 action 逆序还原。"""
    from app.services.audit import list_actions

    actions = await list_actions(incident_id)
    done = 0
    errors: list[str] = []
    for a in reversed(actions):
        if a.rolled_back:
            continue
        spec_tool = _action_to_tool(a.action_type)
        if spec_tool is None:
            errors.append(f"{a.action_type}: 无可执行的回滚工具")
            continue
        res = await rollback_action(
            spec_tool,
            {},
            a.before_snapshot or {},
        )
        await mark_action_rollback(incident_id, a.id, res.get("error"))
        if res.get("ok"):
            done += 1
        else:
            errors.append(f"{a.action_type}: {res.get('error')}")
    return {"rolled_back_actions": done, "errors": errors}


def _action_to_tool(action_type: str) -> str | None:
    """action_type → 可执行回滚的工具名。

    注意：nodes 写入 remediation_actions.action_type 的是**工具名**
    （如 newapi_disable_channel），而不是语义名。同时兼容历史数据里的语义名，
    否则 manual_rollback 会全部匹配不上，一键回滚变成"没有可回滚工具"。
    """
    mapping = {
        # 工具名（当前实际写入值）
        "newapi_disable_channel": "newapi_disable_channel",
        "newapi_restore_channel": "newapi_restore_channel",
        "newapi_test_channel": "newapi_test_channel",
        "purge_archive_logs": "purge_archive_logs",
        "purge_cache_keys": "purge_cache_keys",
        "restart_container": "restart_container",
        # 语义名（历史 / 策略层动作语义，兼容用）
        "disable_channel": "newapi_disable_channel",
        "restore_channel": "newapi_restore_channel",
        "test_channel": "newapi_test_channel",
    }
    return mapping.get(action_type)
