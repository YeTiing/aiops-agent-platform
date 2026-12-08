"""工单查询 / 回滚 / 导出知识库。"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query
from sqlalchemy import func, select

from app.api.deps import require_auth
from app.db import session_scope
from app.models.orm import Incident, KbExportJob, RemediationAction, ToolAuditLog
from app.models.schemas import (
    ActionOut,
    AuditOut,
    IncidentDetail,
    IncidentPage,
    IncidentSummary,
    KbExportResult,
    RollbackResult,
)

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["incidents"])


@router.get("/incidents", response_model=IncidentPage)
async def list_incidents(
    status: str | None = Query(default=None),
    severity: str | None = Query(default=None),
    limit: int = Query(default=50, le=200),
    offset: int = Query(default=0, ge=0),
    _: Any = Depends(require_auth),
) -> IncidentPage:
    stmt = select(Incident)
    count_stmt = select(func.count(Incident.id))
    if status:
        stmt = stmt.where(Incident.status == status)
        count_stmt = count_stmt.where(Incident.status == status)
    if severity:
        stmt = stmt.where(Incident.severity == severity)
        count_stmt = count_stmt.where(Incident.severity == severity)

    stmt = stmt.order_by(Incident.created_at.desc()).limit(limit).offset(offset)

    async with session_scope() as session:
        total = int((await session.execute(count_stmt)).scalar() or 0)
        rows = (await session.execute(stmt)).scalars().all()

    items = [
        IncidentSummary(
            id=r.id,
            title=r.title,
            severity=r.severity,
            status=r.status,
            risk_level=r.risk_level,
            intent=r.intent,
            source=r.source,
            created_at=r.created_at,
            resolved_at=r.resolved_at,
            duration_sec=_duration(r),
        )
        for r in rows
    ]
    return IncidentPage(total=total, items=items)


def _as_aware(dt: datetime | None) -> datetime | None:
    """SQLite 会把 TIMESTAMPTZ 读回成 naive datetime，统一补上 UTC。

    否则 resolved - created 会抛
    "can't subtract offset-naive and offset-aware datetimes"。
    """
    if dt is None:
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=UTC)


def _duration(r: Incident) -> int | None:
    created = _as_aware(r.created_at)
    if created is None:
        return None
    end = _as_aware(r.resolved_at) or datetime.now(UTC)
    return max(0, int((end - created).total_seconds()))


@router.get("/incidents/{incident_id}", response_model=IncidentDetail)
async def get_incident(incident_id: str, _: Any = Depends(require_auth)) -> IncidentDetail:
    async with session_scope() as session:
        inc = await session.get(Incident, incident_id)
        if inc is None:
            raise HTTPException(status_code=404, detail="工单不存在")

        audits = (
            await session.execute(
                select(ToolAuditLog)
                .where(ToolAuditLog.incident_id == incident_id)
                .order_by(ToolAuditLog.id)
            )
        ).scalars().all()
        actions = (
            await session.execute(
                select(RemediationAction)
                .where(RemediationAction.incident_id == incident_id)
                .order_by(RemediationAction.id)
            )
        ).scalars().all()

    return IncidentDetail(
        id=inc.id,
        title=inc.title,
        severity=inc.severity,
        status=inc.status,
        risk_level=inc.risk_level,
        intent=inc.intent,
        created_at=inc.created_at,
        resolved_at=inc.resolved_at,
        duration_sec=_duration(inc),
        fingerprint=inc.fingerprint,
        source=inc.source,
        alert_payload=inc.alert_payload or {},
        root_cause=inc.root_cause,
        remediation_plan=inc.remediation_plan,
        report_md=inc.report_md,
        kb_exported=inc.kb_exported,
        audits=[AuditOut.model_validate(a) for a in audits],
        actions=[ActionOut.model_validate(a) for a in actions],
    )


@router.post("/incidents/{incident_id}/rollback", response_model=RollbackResult)
async def rollback_incident(
    incident_id: str, _: Any = Depends(require_auth)
) -> RollbackResult:
    from app.agent.verifier import manual_rollback

    async with session_scope() as session:
        inc = await session.get(Incident, incident_id)
        if inc is None:
            raise HTTPException(status_code=404, detail="工单不存在")

    res = await manual_rollback(incident_id)

    async with session_scope() as session:
        inc = await session.get(Incident, incident_id)
        if inc is not None:
            inc.status = "rolled_back" if res["rolled_back_actions"] else inc.status
            inc.updated_at = datetime.now(UTC)

    return RollbackResult(
        incident_id=incident_id,
        rolled_back_actions=res["rolled_back_actions"],
        errors=res["errors"],
        message=(
            f"已回滚 {res['rolled_back_actions']} 个动作"
            if res["rolled_back_actions"]
            else "没有可回滚的动作"
        ),
    )


@router.post("/incidents/{incident_id}/export-kb", response_model=KbExportResult)
async def export_to_kb(
    incident_id: str,
    background: BackgroundTasks,
    _: Any = Depends(require_auth),
) -> KbExportResult:
    async with session_scope() as session:
        inc = await session.get(Incident, incident_id)
        if inc is None:
            raise HTTPException(status_code=404, detail="工单不存在")
        if inc.status not in ("resolved", "rolled_back", "rejected", "failed"):
            raise HTTPException(
                status_code=409, detail=f"工单仍处于 {inc.status}，请等闭环后再沉淀"
            )
        job = KbExportJob(incident_id=incident_id, status="pending")
        session.add(job)
        await session.flush()
        job_id = int(job.id)

    background.add_task(_export_job, incident_id, job_id)
    return KbExportResult(
        incident_id=incident_id, job_id=job_id, status="pending", doc_path=None
    )


async def _export_job(incident_id: str, job_id: int) -> None:
    from app.rag.ingest import ingest_text

    async with session_scope() as session:
        inc = await session.get(Incident, incident_id)
        job = await session.get(KbExportJob, job_id)
        if inc is None or job is None:
            return
        job.status = "running"
        title = f"复盘：{inc.title[:80]}"
        content = (
            f"# {title}\n\n"
            f"## 元数据\n"
            f"- 工单：{inc.id}\n"
            f"- 严重级别：{inc.severity}\n"
            f"- 风险等级：{inc.risk_level or '-'}\n"
            f"- 状态：{inc.status}\n"
            f"- 创建时间：{inc.created_at}\n\n"
            f"## 根因\n{inc.root_cause or '（未给出）'}\n\n"
            f"## 处置方案\n```json\n{inc.remediation_plan}\n```\n\n"
            f"## 报告\n{inc.report_md or '（无）'}\n"
        )
        path = f"postmortem/incident_{incident_id}.md"

    try:
        await ingest_text(
            title=title,
            content=content,
            source_path=path,
            category="postmortem",
            service="postmortem",
        )
        async with session_scope() as session:
            job = await session.get(KbExportJob, job_id)
            inc = await session.get(Incident, incident_id)
            if job is not None:
                job.status = "done"
                job.doc_path = path
                job.finished_at = datetime.now(UTC)
            if inc is not None:
                inc.kb_exported = True
    except Exception as exc:  # noqa: BLE001
        log.exception("export kb failed for %s", incident_id)
        async with session_scope() as session:
            job = await session.get(KbExportJob, job_id)
            if job is not None:
                job.status = "failed"
                job.error = str(exc)[:800]
                job.finished_at = datetime.now(UTC)


@router.get("/incidents/{incident_id}/audits", response_model=list[AuditOut])
async def get_audits(incident_id: str, _: Any = Depends(require_auth)) -> list[AuditOut]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(ToolAuditLog)
                .where(ToolAuditLog.incident_id == incident_id)
                .order_by(ToolAuditLog.id)
            )
        ).scalars().all()
    return [AuditOut.model_validate(r) for r in rows]
