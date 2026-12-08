"""告警接入：POST /api/v1/webhook/alertmanager

流程（文档 8.3）：
  Alertmanager → 本接口 → Redis 指纹去重 → 异步拉起 LangGraph 排障任务

ANALYSIS A2：resolved 不丢，走独立处理；只有 firing 进图。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select

from app.agent.graph import graph_config, init_checkpointer
from app.api.deps import require_auth
from app.api.metrics import ALERTS_RECEIVED, INCIDENTS_PENDING_APPROVAL, INCIDENTS_TOTAL
from app.db import session_scope
from app.models.orm import Incident
from app.models.schemas import AlertAccepted, AlertmanagerPayload
from app.services.alert_dedup import alert_title, fingerprint_of, severity_of, should_process

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["webhook"])

# 后台任务集：防止 GC 掉正在跑的任务；同时供关闭时统一回收
_BACKGROUND: set[asyncio.Task[Any]] = set()


def _new_incident_id() -> str:
    return "inc_" + datetime.now(UTC).strftime("%Y%m%d_%H%M%S_") + f"{id(object()):x}"[-6:]


async def drain_background(timeout: float = 30.0) -> int:
    """等待/取消所有后台排障任务。

    为什么必须有：webhook 用 create_task 拉起图，若进程退出前不回收，
    协程会挂到解释器关闭，表现为 "coroutine ... was never awaited"，
    并在测试中导致 pytest 卡住不退出。
    """
    if not _BACKGROUND:
        return 0
    pending = list(_BACKGROUND)
    done, still = await asyncio.wait(pending, timeout=timeout)
    for t in still:
        t.cancel()
    if still:
        await asyncio.gather(*still, return_exceptions=True)
    _BACKGROUND.clear()
    return len(done)


async def _run_incident(incident_id: str) -> None:
    """在后台跑完整个图。L2 会 interrupt 挂起，等审批回调 resume。"""
    from app.agent.graph import get_graph

    async with session_scope() as session:
        inc = await session.get(Incident, incident_id)
        if inc is None:
            log.error("incident %s not found before run", incident_id)
            return
        initial_state: dict[str, Any] = {
            "incident_id": incident_id,
            "source": "alert",
            "alert_payload": inc.alert_payload or {},
            "query": inc.title or "",
            "evidences": [],
            "tool_calls_used": 0,
            "approval_status": "auto",
        }

    graph = get_graph()
    try:
        await graph.ainvoke(initial_state, config=graph_config(incident_id))
    except Exception as exc:  # noqa: BLE001
        log.exception("incident %s failed: %s", incident_id, exc)
        async with session_scope() as session:
            inc = await session.get(Incident, incident_id)
            if inc is not None:
                inc.status = "failed"
                inc.root_cause = (
                    (inc.root_cause or "") + f"\n[执行异常] {type(exc).__name__}: {exc}"[:500]
                )
                inc.updated_at = datetime.now(UTC)


def _spawn(coro: Any) -> None:
    task = asyncio.create_task(coro)
    _BACKGROUND.add(task)
    task.add_done_callback(_BACKGROUND.discard)


async def _create_incident(alert: dict[str, Any], payload: AlertmanagerPayload) -> str:
    incident_id = _new_incident_id()
    fp = fingerprint_of(alert)
    async with session_scope() as session:
        session.add(
            Incident(
                id=incident_id,
                fingerprint=fp,
                source="alert",
                title=alert_title(alert),
                severity=severity_of(alert),
                status="running",
                alert_payload={
                    "alerts": [alert],
                    "groupLabels": payload.groupLabels,
                    "commonLabels": payload.commonLabels,
                    "commonAnnotations": payload.commonAnnotations,
                },
            )
        )
    INCIDENTS_TOTAL.labels(source="alert", severity=severity_of(alert)).inc()
    return incident_id


@router.post("/webhook/alertmanager", response_model=AlertAccepted)
async def alertmanager_webhook(
    payload: AlertmanagerPayload,
    _: Any = Depends(require_auth),
) -> AlertAccepted:
    accepted = 0
    deduped = 0
    skipped_resolved = 0
    incident_ids: list[str] = []

    if payload.status == "resolved" and not payload.alerts:
        # 整组 resolved
        ALERTS_RECEIVED.labels(result="resolved").inc()
        return AlertAccepted(accepted=0, deduped=0, incident_ids=[], skipped_resolved=1)

    for alert in payload.alerts:
        a = alert.model_dump()
        a.setdefault("status", payload.status)
        a.setdefault("annotations", payload.commonAnnotations)

        ok, reason = await should_process(a)
        if not ok:
            if reason == "resolved":
                skipped_resolved += 1
                ALERTS_RECEIVED.labels(result="resolved").inc()
            else:
                deduped += 1
                ALERTS_RECEIVED.labels(result="deduped").inc()
            continue

        incident_id = await _create_incident(a, payload)
        incident_ids.append(incident_id)
        accepted += 1
        ALERTS_RECEIVED.labels(result="accepted").inc()

        await init_checkpointer()
        _spawn(_run_incident(incident_id))

    if accepted:
        log.info(
            "accepted %d alerts (deduped=%d, resolved=%d)", accepted, deduped, skipped_resolved
        )
    return AlertAccepted(
        accepted=accepted,
        deduped=deduped,
        incident_ids=incident_ids,
        skipped_resolved=skipped_resolved,
    )


@router.post("/webhook/alertmanager/raw")
async def alertmanager_webhook_raw(
    request: Request, _: Any = Depends(require_auth)
) -> dict[str, Any]:
    """兼容调试入口：直接收原始 JSON（不需要严格 schema）。"""
    body = await request.json()
    alerts = body.get("alerts") or []
    return {"received": len(alerts), "status": body.get("status", "firing")}
