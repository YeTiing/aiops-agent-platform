"""New API 业务插件 MCP 工具（可插拔替换）。

对应文档 6.3：
  newapi_query_channel_errors(channel_id, minutes=10) [L0]
  newapi_list_healthy_backups(model_name) [L0]
  newapi_set_channel_status(channel_id, status, weight) [L1/L2 动态判定]

关键设计（ANALYSIS A1）：
- 本插件所有写操作只写 status=2（手动禁用）作为"摘除"，
  绝不写 status=3（自动禁用）—— 3 会被 New API 自身的渠道测试翻回 1，
  导致自愈动作被静默回滚而误判"已恢复"。
- 恢复渠道（写 1）只允许走 L2 审批动作 restore_channel。
- 只读库访问强制带时间下界 + 查询超时，超时抛错而非返回空（否则会误判）。
"""

from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from app.config import settings
from app.mcp_servers.registry import ToolError, tool

log = logging.getLogger(__name__)

# 渠道状态语义（New API）
STATUS_ENABLED = 1
STATUS_MANUAL_DISABLED = 2
STATUS_AUTO_DISABLED = 3

STATUS_TEXT = {
    STATUS_ENABLED: "启用",
    STATUS_MANUAL_DISABLED: "手动禁用",
    STATUS_AUTO_DISABLED: "自动禁用",
}

_engine: AsyncEngine | None = None


def _get_engine() -> AsyncEngine:
    global _engine
    if _engine is None:
        if not settings.newapi_db_url:
            raise ToolError(
                "newapi_not_configured",
                "NEWAPI_DB_URL 未配置，无法查询 New API 业务库",
            )
        url = settings.newapi_db_url
        kwargs: dict[str, Any] = {"pool_pre_ping": True, "pool_size": 3, "pool_recycle": 1800}
        if not url.startswith(("postgresql", "postgres")):
            kwargs["connect_args"] = {"connect_timeout": 5}
        _engine = create_async_engine(url, **kwargs)
        log.info("newapi biz engine created (%s)", "pg" if "postgres" in url else "mysql")
    return _engine


async def dispose_engine() -> None:
    global _engine
    if _engine is not None:
        await _engine.dispose()
        _engine = None


def _is_pg() -> bool:
    return settings.newapi_db_url.startswith(("postgresql", "postgres"))


def _ago(minutes: int) -> str:
    if _is_pg():
        return f"now() - INTERVAL '{int(minutes)} minutes'"
    return f"DATE_SUB(NOW(), INTERVAL {int(minutes)} MINUTE)"


def _models_of(raw: str | None) -> list[str]:
    return [m.strip() for m in (raw or "").split(",") if m.strip()]


# ═══════════════ L0: 渠道错误聚合 ═══════════════
@tool(
    "newapi_query_channel_errors",
    "聚合指定渠道最近 N 分钟的错误码分布、耗时与失败样本（只读）。",
    "L0",
    parameters={
        "type": "object",
        "properties": {
            "channel_id": {"type": "integer", "description": "渠道 ID；0 表示全部渠道"},
            "minutes": {"type": "integer", "default": 10},
            "sample": {"type": "integer", "description": "失败样本条数", "default": 5},
        },
        "required": ["channel_id"],
    },
    plugin="newapi",
)
async def newapi_query_channel_errors(
    channel_id: int, minutes: int = 10, sample: int = 5
) -> dict[str, Any]:
    minutes = max(1, min(minutes, 180))
    where_channel = "" if not channel_id else "AND channel_id = :channel_id"
    params: dict[str, Any] = {"minutes": minutes}
    if channel_id:
        params["channel_id"] = channel_id

    sql_agg = f"""
        SELECT
            channel_id,
            COUNT(*)                                            AS total,
            SUM(CASE WHEN type = 2 THEN 1 ELSE 0 END)            AS consume,
            SUM(CASE WHEN type = 5 THEN 1 ELSE 0 END)            AS errors,
            AVG(CASE WHEN use_time > 0 THEN use_time END)         AS avg_use_time,
            MAX(use_time)                                        AS max_use_time,
            SUM(COALESCE(prompt_tokens, 0) + COALESCE(completion_tokens, 0)) AS tokens
        FROM logs
        WHERE created_at >= {_ago(minutes)}
          {where_channel}
        GROUP BY channel_id
        ORDER BY total DESC
    """
    # New API 的 logs.type：1 充值 2 消费 3 管理 4 系统 5 错误
    sql_err = f"""
        SELECT channel_id, COALESCE(content, '') AS content, created_at
        FROM logs
        WHERE created_at >= {_ago(minutes)}
          AND type = 5
          {where_channel}
        ORDER BY id DESC
        LIMIT :sample
    """

    engine = _get_engine()
    try:
        async with engine.connect() as conn:
            agg = (await conn.execute(text(sql_agg), params)).mappings().all()
            errs = (
                await conn.execute(text(sql_err), {**params, "sample": max(1, min(sample, 20))})
            ).mappings().all()
    except Exception as exc:  # noqa: BLE001
        raise ToolError("newapi_query_failed", f"业务库查询失败: {exc}") from exc

    rows = [
        {
            "channel_id": int(r["channel_id"] or 0),
            "total": int(r["total"] or 0),
            "consume": int(r["consume"] or 0),
            "errors": int(r["errors"] or 0),
            "avg_use_time": round(float(r["avg_use_time"] or 0), 2),
            "max_use_time": round(float(r["max_use_time"] or 0), 2),
            "tokens": int(r["tokens"] or 0),
        }
        for r in agg
    ]
    samples = [
        {
            "channel_id": int(r["channel_id"] or 0),
            "content": str(r["content"])[:300],
            "created_at": str(r["created_at"]),
        }
        for r in errs
    ]
    total_err = sum(r["errors"] for r in rows)
    return {
        "summary": (
            f"近 {minutes} 分钟：{len(rows)} 个渠道有记录，错误 {total_err} 条"
        ),
        "window_minutes": minutes,
        "channels": rows,
        "error_samples": samples,
    }


# ═══════════════ L0: 查询健康备用渠道 ═══════════════
@tool(
    "newapi_list_healthy_backups",
    "查询某模型下除指定渠道外、状态为启用的备用渠道（用于切流前校验）。",
    "L0",
    parameters={
        "type": "object",
        "properties": {
            "model_name": {"type": "string"},
            "exclude_channel_id": {"type": "integer", "default": 0},
        },
        "required": ["model_name"],
    },
    plugin="newapi",
)
async def newapi_list_healthy_backups(
    model_name: str, exclude_channel_id: int = 0
) -> dict[str, Any]:
    sql = """
        SELECT id, COALESCE(name, '') AS name, status, COALESCE(models, '') AS models,
               COALESCE(weight, 0) AS weight
        FROM channels
        ORDER BY id
    """
    engine = _get_engine()
    try:
        async with engine.connect() as conn:
            rows = (await conn.execute(text(sql))).mappings().all()
    except Exception as exc:  # noqa: BLE001
        raise ToolError("newapi_query_failed", f"业务库查询失败: {exc}") from exc

    target = model_name.strip().lower()
    healthy = []
    for r in rows:
        cid = int(r["id"])
        if cid == exclude_channel_id:
            continue
        if int(r["status"] or 0) != STATUS_ENABLED:
            continue
        models = [m.lower() for m in _models_of(r["models"])]
        # 空 models 视为通配渠道，也算可用备用
        if models and target not in models:
            continue
        healthy.append(
            {
                "channel_id": cid,
                "name": str(r["name"] or f"channel-{cid}"),
                "weight": int(r["weight"] or 0),
                "status": STATUS_TEXT.get(int(r["status"]), "未知"),
            }
        )

    return {
        "summary": (
            f"模型 {model_name} 有 {len(healthy)} 个健康备用渠道"
            if healthy
            else f"模型 {model_name} 没有健康备用渠道（禁止自动摘除）"
        ),
        "model_name": model_name,
        "healthy_count": len(healthy),
        "healthies": healthy,
    }


# ═══════════════ L0: 渠道快照 ═══════════════
@tool(
    "newapi_get_channel_snapshot",
    "读取指定渠道当前状态的完整快照，变更前必须先调用以保存回滚依据。",
    "L0",
    parameters={
        "type": "object",
        "properties": {"channel_id": {"type": "integer"}},
        "required": ["channel_id"],
    },
    plugin="newapi",
)
async def newapi_get_channel_snapshot(channel_id: int) -> dict[str, Any]:
    sql = """
        SELECT id, COALESCE(name, '') AS name, status,
               COALESCE(weight, 0) AS weight, COALESCE(models, '') AS models,
               COALESCE(priority, 0) AS priority
        FROM channels WHERE id = :channel_id
    """
    engine = _get_engine()
    try:
        async with engine.connect() as conn:
            row = (
                await conn.execute(text(sql), {"channel_id": channel_id})
            ).mappings().first()
    except Exception as exc:  # noqa: BLE001
        raise ToolError("newapi_query_failed", f"业务库查询失败: {exc}") from exc

    if row is None:
        raise ToolError("channel_not_found", f"渠道 {channel_id} 不存在")

    snap = {
        "channel_id": int(row["id"]),
        "name": str(row["name"] or f"channel-{row['id']}"),
        "status": int(row["status"] or 0),
        "status_text": STATUS_TEXT.get(int(row["status"] or 0), "未知"),
        "weight": int(row["weight"] or 0),
        "priority": int(row["priority"] or 0),
        "models": _models_of(row["models"]),
    }
    return {
        "summary": f"渠道 {snap['channel_id']} 当前 {snap['status_text']} / weight={snap['weight']}",
        "snapshot": snap,
    }


# ═══════════════ L1: 摘除渠道（写 status=2） ═══════════════
@tool(
    "newapi_disable_channel",
    "把故障渠道置为手动禁用（status=2），摘出流量。L1 动作，需 Pre-Check 通过。",
    "L1",
    parameters={
        "type": "object",
        "properties": {
            "channel_id": {"type": "integer"},
            "reason": {"type": "string", "description": "处置原因，写入审计"},
            "model_name": {
                "type": "string",
                "description": "该渠道承载的模型，仅用于策略引擎校验备用渠道，不参与写库",
            },
        },
        "required": ["channel_id"],
    },
    concurrency_safe=False,
    plugin="newapi",
    action_type="disable_channel",
    semantics="reversible",
)
async def newapi_disable_channel(
    channel_id: int, reason: str = "", model_name: str | None = None
) -> dict[str, Any]:
    # model_name 只用于 policy 层的备用渠道校验（由 plan 传入），
    # 写库时忽略。保留该参数是为了让 policy 不必二次反查渠道模型。
    _ = model_name
    if not settings.execution_allowed:
        return {
            "summary": f"[DRY-RUN] 本应把渠道 {channel_id} 置为手动禁用（execute_mode={settings.execute_mode}）",
            "dry_run": True,
            "channel_id": channel_id,
            "target_status": STATUS_MANUAL_DISABLED,
        }

    engine = _get_engine()
    try:
        async with engine.begin() as conn:
            result = await conn.execute(
                text("UPDATE channels SET status = :status WHERE id = :cid"),
                {"status": STATUS_MANUAL_DISABLED, "cid": channel_id},
            )
            if result.rowcount == 0:
                raise ToolError("channel_not_found", f"渠道 {channel_id} 不存在")
    except ToolError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ToolError("newapi_write_failed", f"写入失败: {exc}") from exc

    return {
        "summary": f"渠道 {channel_id} 已置为手动禁用（status=2），原因：{reason or '未说明'}",
        "channel_id": channel_id,
        "status": STATUS_MANUAL_DISABLED,
        "applied": True,
    }


# ═══════════════ L2: 恢复渠道（写 status=1） ═══════════════
@tool(
    "newapi_restore_channel",
    "把渠道恢复为启用（status=1）。属于 L2 高危动作，必须人工审批或人工一键回滚。",
    "L2",
    parameters={
        "type": "object",
        "properties": {
            "channel_id": {"type": "integer"},
            "weight": {"type": "integer", "description": "可选，同时恢复权重"},
        },
        "required": ["channel_id"],
    },
    concurrency_safe=False,
    plugin="newapi",
    action_type="restore_channel",
    semantics="reversible",
)
async def newapi_restore_channel(
    channel_id: int, weight: int | None = None
) -> dict[str, Any]:
    if not settings.execution_allowed:
        return {
            "summary": f"[DRY-RUN] 本应恢复渠道 {channel_id} 为启用",
            "dry_run": True,
            "channel_id": channel_id,
        }

    sql = "UPDATE channels SET status = :status"
    params: dict[str, Any] = {"status": STATUS_ENABLED, "cid": channel_id}
    if weight is not None:
        sql += ", weight = :weight"
        params["weight"] = weight
    sql += " WHERE id = :cid"

    engine = _get_engine()
    try:
        async with engine.begin() as conn:
            result = await conn.execute(text(sql), params)
            if result.rowcount == 0:
                raise ToolError("channel_not_found", f"渠道 {channel_id} 不存在")
    except ToolError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ToolError("newapi_write_failed", f"写入失败: {exc}") from exc

    return {
        "summary": f"渠道 {channel_id} 已恢复启用（status=1）",
        "channel_id": channel_id,
        "status": STATUS_ENABLED,
        "applied": True,
    }


# ═══════════════ L1: 触发渠道测速（走公开 API） ═══════════════
@tool(
    "newapi_test_channel",
    "触发 New API 对某渠道的连通性测速，使其状态从自动禁用恢复为启用（如果上游已恢复）。",
    "L1",
    parameters={
        "type": "object",
        "properties": {"channel_id": {"type": "integer"}},
        "required": ["channel_id"],
    },
    concurrency_safe=False,
    plugin="newapi",
    action_type="test_channel",
    semantics="reversible",
)
async def newapi_test_channel(channel_id: int) -> dict[str, Any]:
    if not settings.execution_allowed:
        return {
            "summary": f"[DRY-RUN] 本应触发渠道 {channel_id} 测速",
            "dry_run": True,
            "channel_id": channel_id,
        }
    if not (settings.newapi_api_base and settings.newapi_admin_token):
        raise ToolError(
            "newapi_api_not_configured",
            "NEWAPI_API_BASE / NEWAPI_ADMIN_TOKEN 未配置，无法触发测速",
        )

    import httpx

    url = f"{settings.newapi_api_base}/api/channel/test/{channel_id}"
    headers = {"Authorization": f"Bearer {settings.newapi_admin_token}"}
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(15)) as client:
            resp = await client.get(url, headers=headers)
    except Exception as exc:  # noqa: BLE001
        raise ToolError("newapi_api_failed", f"测速接口调用失败: {exc}") from exc

    if resp.status_code != 200:
        raise ToolError(
            "newapi_api_failed", f"测速接口返回 {resp.status_code}: {resp.text[:200]}"
        )
    body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
    ok = bool(body.get("success", True))
    return {
        "summary": f"渠道 {channel_id} 测速{'成功' if ok else '失败'}",
        "channel_id": channel_id,
        "success": ok,
        "detail": str(body)[:500],
    }


# ═══════════════ L1: 清理过期归档日志（destructive → 隔离区） ═══════════════
@tool(
    "purge_archive_logs",
    "清理超过 N 天的归档日志文件。destructive 动作：默认先移到隔离区而非直接删除。",
    "L1",
    parameters={
        "type": "object",
        "properties": {
            "path": {"type": "string", "description": "日志目录绝对路径"},
            "older_than_days": {"type": "integer", "default": 30},
            "max_files": {"type": "integer", "default": 50},
        },
        "required": ["path"],
    },
    concurrency_safe=False,
    action_type="purge_archive_logs",
    semantics="destructive",
)
async def purge_archive_logs(
    path: str, older_than_days: int = 30, max_files: int = 50
) -> dict[str, Any]:
    """ANALYSIS A3：destructive 动作必须先落隔离区副本，回滚靠搬回。"""
    import os
    import shutil
    import time

    allowed_root = os.getenv("AIOPS_LOG_PURGE_ROOT", "").strip()
    real = os.path.realpath(path)
    if allowed_root and not real.startswith(os.path.realpath(allowed_root)):
        raise ToolError(
            "not_allowed", f"{path} 不在允许清理的根目录 {allowed_root} 下"
        )
    if not os.path.isdir(real):
        raise ToolError("path_not_found", f"目录不存在: {path}")

    cutoff = time.time() - older_than_days * 86400
    candidates = []
    for entry in os.scandir(real):
        if not entry.is_file():
            continue
        try:
            st = entry.stat()
        except OSError:
            continue
        if st.st_mtime < cutoff:
            candidates.append((entry.path, st.st_size, entry.name))
    candidates.sort(key=lambda x: x[1], reverse=True)
    candidates = candidates[: max(1, min(max_files, 200))]

    if not candidates:
        return {"summary": f"{path} 下没有超过 {older_than_days} 天的日志", "count": 0, "quarantined": []}

    if not settings.execution_allowed:
        return {
            "summary": f"[DRY-RUN] 本应隔离 {len(candidates)} 个过期日志文件",
            "dry_run": True,
            "count": len(candidates),
            "candidates": [c[2] for c in candidates],
        }

    quarantine = os.path.join(real, ".aiops_quarantine", str(int(time.time())))
    os.makedirs(quarantine, exist_ok=True)

    moved = []
    for src, size, name in candidates:
        dst = os.path.join(quarantine, name)
        try:
            shutil.move(src, dst)
            moved.append({"name": name, "size": size, "quarantined_to": dst})
        except OSError as exc:
            log.warning("quarantine move failed for %s: %s", src, exc)

    return {
        "summary": f"隔离 {len(moved)} 个过期日志（可回滚，副本在 {quarantine}）",
        "count": len(moved),
        "quarantine_dir": quarantine,
        "quarantined": moved,
        "mode": "quarantine",
    }


# ═══════════════ L1: 清理缓存 Key（destructive → DUMP 存档） ═══════════════
@tool(
    "purge_cache_keys",
    "按模式清理 Redis 缓存 Key。destructive 动作：先 DUMP 存档再删，回滚时 RESTORE。",
    "L1",
    parameters={
        "type": "object",
        "properties": {
            "pattern": {"type": "string", "description": "如 cache:model:*"},
            "max_keys": {"type": "integer", "default": 100},
        },
        "required": ["pattern"],
    },
    concurrency_safe=False,
    action_type="purge_cache_keys",
    semantics="destructive",
)
async def purge_cache_keys(pattern: str, max_keys: int = 100) -> dict[str, Any]:
    from app.redis_client import get_kv

    # 只允许清理本项目管理的缓存前缀，防止误删业务 key
    allowed_prefixes = tuple(
        p.strip()
        for p in os.getenv(
            "AIOPS_CACHE_PURGE_PREFIXES", "cache:,aiops:,tmp:"
        ).split(",")
        if p.strip()
    )
    if allowed_prefixes and not pattern.startswith(allowed_prefixes):
        raise ToolError(
            "not_allowed",
            f"pattern {pattern} 不在允许前缀内（{', '.join(allowed_prefixes)}）",
        )

    kv = get_kv()
    # 内存后端不支持 SCAN；生产 Redis 才有 keys()
    keys_fn = getattr(kv, "scan_keys", None)
    if keys_fn is None:
        return {
            "summary": f"[dev] 内存后端不支持按模式清理 {pattern}",
            "skipped": True,
            "pattern": pattern,
        }
    keys = await keys_fn(pattern, max_keys)
    if not keys:
        return {"summary": f"无匹配 Key: {pattern}", "count": 0}

    if not settings.execution_allowed:
        return {"summary": f"[DRY-RUN] 本应清理 {len(keys)} 个 Key", "dry_run": True, "keys": keys}

    dumped = []
    for k in keys:
        raw = await kv.get(k)
        if raw is not None:
            dumped.append({"key": k, "value": raw})
    for k in keys:
        await kv.delete(k)

    return {
        "summary": f"清理 {len(keys)} 个 Key（已存档可回滚）",
        "count": len(keys),
        "mode": "dump",
        "dump": dumped,
    }


import os  # noqa: E402  (放末尾避免与函数内局部 import 混淆)
