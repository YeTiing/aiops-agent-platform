"""告警防风暴：指纹去重 + 冷却窗口 + 并发安全的告警队列。

ANALYSIS A2 关键决策：
- 只有 firing 走指纹锁；resolved 走独立 key 并释放 firing 锁。
- 锁窗口 300s 必须小于 Alertmanager 的 group_interval(5m)，
  避免"锁还没过期但 AM 已发下一组"造成漏处理。
"""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from app.config import settings
from app.redis_client import (
    is_alert_resolved,
    mark_alert_resolved,
    try_acquire_alert_lock,
)

log = logging.getLogger(__name__)


def fingerprint_of(alert: dict[str, Any]) -> str:
    """优先用 Alertmanager 给的 fingerprint；否则按 labels 稳定哈希。"""
    fp = alert.get("fingerprint")
    if fp:
        return str(fp)
    labels = alert.get("labels") or {}
    raw = json.dumps(labels, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()[:16]


def alert_title(alert: dict[str, Any]) -> str:
    labels = alert.get("labels") or {}
    ann = alert.get("annotations") or {}
    name = labels.get("alertname", "unknown")
    summary = ann.get("summary") or ann.get("description") or ""
    return f"{name}: {summary[:120]}" if summary else name


def severity_of(alert: dict[str, Any]) -> str:
    labels = alert.get("labels") or {}
    sev = (labels.get("severity") or "warning").lower()
    return sev if sev in ("info", "warning", "critical", "fatal") else "warning"


async def should_process(alert: dict[str, Any]) -> tuple[bool, str]:
    """返回 (是否处理, 原因)。"""
    status = str(alert.get("status") or "firing")
    fp = fingerprint_of(alert)

    if status == "resolved":
        await mark_alert_resolved(fp)
        return False, "resolved"

    if await is_alert_resolved(fp):
        # 刚才发过 resolved，说明这次 firing 是旧告警的重放
        log.info("skip firing for %s: recently resolved", fp)
        return False, "recently_resolved"

    ok = await try_acquire_alert_lock(fp)
    if not ok:
        return False, f"deduped (ttl={settings.alert_dedup_ttl}s)"
    return True, "accepted"


def summarize_payload(alerts: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "total": len(alerts),
        "by_severity": _count_by(alerts, "severity"),
        "by_alertname": _count_by(alerts, "alertname"),
    }


def _count_by(alerts: list[dict[str, Any]], key: str) -> dict[str, int]:
    out: dict[str, int] = {}
    for a in alerts:
        v = str((a.get("labels") or {}).get(key) or "unknown")
        out[v] = out.get(v, 0) + 1
    return out
