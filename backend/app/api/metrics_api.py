"""平台自监控：GET /metrics（Prometheus）、GET /api/v1/self-metrics（JSON）。"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from sqlalchemy import func, select

from app.api.deps import require_auth
from app.db import session_scope
from app.models.orm import Incident, RemediationAction, ToolAuditLog
from app.models.schemas import SelfMetrics

router = APIRouter(tags=["metrics"])


@router.get("/metrics")
async def prometheus_metrics() -> Response:
    # /metrics 通常被 Prometheus 直接抓取，不做 token 校验（内网）
    return Response(content=generate_latest(), media_type=CONTENT_TYPE_LATEST.split(";")[0])


@router.get("/api/v1/self-metrics", response_model=SelfMetrics)
async def self_metrics(_: Any = Depends(require_auth)) -> SelfMetrics:
    now = datetime.now(UTC)
    day_ago = now - timedelta(hours=24)

    async with session_scope() as session:
        total = int((await session.execute(select(func.count(Incident.id)))).scalar() or 0)
        last24 = int(
            (
                await session.execute(
                    select(func.count(Incident.id)).where(Incident.created_at >= day_ago)
                )
            ).scalar()
            or 0
        )
        pending = int(
            (
                await session.execute(
                    select(func.count(Incident.id)).where(
                        Incident.status == "pending_approval"
                    )
                )
            ).scalar()
            or 0
        )
        auto_remediated = int(
            (
                await session.execute(
                    select(func.count(RemediationAction.id)).where(
                        RemediationAction.executed_at >= day_ago,
                        RemediationAction.risk_level == "L1",
                        RemediationAction.rolled_back.is_(False),
                    )
                )
            ).scalar()
            or 0
        )
        rollback = int(
            (
                await session.execute(
                    select(func.count(RemediationAction.id)).where(
                        RemediationAction.executed_at >= day_ago,
                        RemediationAction.rolled_back.is_(True),
                    )
                )
            ).scalar()
            or 0
        )
        tool_calls = int(
            (
                await session.execute(
                    select(func.count(ToolAuditLog.id)).where(
                        ToolAuditLog.created_at >= day_ago
                    )
                )
            ).scalar()
            or 0
        )
        resolved_rows = (
            await session.execute(
                select(Incident.created_at, Incident.resolved_at).where(
                    Incident.resolved_at.is_not(None),
                    Incident.created_at >= day_ago,
                )
            )
        ).all()

    mttr: float | None = None
    if resolved_rows:
        durations = []
        for created, resolved in resolved_rows:
            c = created if created.tzinfo else created.replace(tzinfo=UTC)
            r = resolved if resolved.tzinfo else resolved.replace(tzinfo=UTC)
            durations.append((r - c).total_seconds())
        mttr = round(sum(durations) / len(durations), 1)

    return SelfMetrics(
        incidents_total=total,
        incidents_24h=last24,
        pending_approval=pending,
        auto_remediated_24h=auto_remediated,
        rollback_24h=rollback,
        avg_mttr_seconds=mttr,
        tool_calls_24h=tool_calls,
    )
