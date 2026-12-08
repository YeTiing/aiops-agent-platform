"""审批回调：POST /api/v1/approvals/{incident_id}

ANALYSIS B2 关键实现：
审批是**另一个 HTTP 请求、另一个进程**，要用固定 thread_id=incident_id
调 Command(resume=...) 唤醒图；checkpointer 保证状态不丢。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from langgraph.types import Command

from app.agent.graph import graph_config, init_checkpointer
from app.api.deps import require_approver
from app.api.deps import Principal
from app.db import session_scope
from app.models.orm import Incident, RemediationAction
from app.models.schemas import ApprovalRequest, ApprovalResult

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["approvals"])


async def _resume(incident_id: str, decision: dict[str, Any]) -> dict[str, Any]:
    from app.agent.graph import get_graph

    await init_checkpointer()
    graph = get_graph()
    return await graph.ainvoke(
        Command(resume=decision), config=graph_config(incident_id)
    )


@router.post("/approvals/{incident_id}", response_model=ApprovalResult)
async def approve_incident(
    incident_id: str,
    req: ApprovalRequest,
    principal: Principal = Depends(require_approver),
) -> ApprovalResult:
    async with session_scope() as session:
        inc = await session.get(Incident, incident_id)
        if inc is None:
            raise HTTPException(status_code=404, detail="工单不存在")
        if inc.status != "pending_approval":
            raise HTTPException(
                status_code=409,
                detail=f"工单当前状态为 {inc.status}，不处于待审批",
            )

    decision = {
        "decision": req.decision,
        "comment": req.comment,
        "approver": principal.name,
        "decided_at": datetime.now(UTC).isoformat(),
    }

    # 乐观锁：先置状态避免重复审批并发
    async with session_scope() as session:
        inc = await session.get(Incident, incident_id)
        if inc is not None:
            inc.status = "approved" if req.decision == "approve" else "rejected"
            inc.updated_at = datetime.now(UTC)
        from sqlalchemy import select

        rows = (
            await session.execute(
                select(RemediationAction).where(
                    RemediationAction.incident_id == incident_id,
                    RemediationAction.approval_status == "pending",
                )
            )
        ).scalars().all()
        for r in rows:
            r.approval_status = "approved" if req.decision == "approve" else "rejected"
            r.approver = principal.name
            r.approved_at = datetime.now(UTC)

    try:
        result = await asyncio.wait_for(_resume(incident_id, decision), timeout=600)
    except TimeoutError:
        log.exception("resume timeout for %s", incident_id)
        raise HTTPException(status_code=504, detail="恢复执行超时") from None
    except Exception as exc:  # noqa: BLE001
        log.exception("resume failed for %s", incident_id)
        async with session_scope() as session:
            inc = await session.get(Incident, incident_id)
            if inc is not None:
                inc.status = "failed"
                inc.report_md = (inc.report_md or "") + f"\n[审批恢复失败] {exc}"[:400]
        raise HTTPException(status_code=500, detail=f"恢复执行失败: {exc}") from exc

    async with session_scope() as session:
        inc = await session.get(Incident, incident_id)
        final_status = inc.status if inc else "unknown"

    return ApprovalResult(
        incident_id=incident_id,
        decision=req.decision,
        status=final_status,
        message=(
            "已批准，执行并复检完成"
            if req.decision == "approve"
            else "已拒绝，仅保留排障报告"
        ),
    )


@router.get("/approvals/pending")
async def list_pending(_: Any = Depends(require_approver)) -> dict[str, Any]:
    from sqlalchemy import select

    async with session_scope() as session:
        rows = (
            await session.execute(
                select(Incident)
                .where(Incident.status == "pending_approval")
                .order_by(Incident.created_at.desc())
                .limit(50)
            )
        ).scalars().all()

    return {
        "total": len(rows),
        "items": [
            {
                "incident_id": r.id,
                "title": r.title,
                "severity": r.severity,
                "risk_level": r.risk_level,
                "root_cause": r.root_cause,
                "plan": r.remediation_plan,
                "created_at": r.created_at.isoformat() if r.created_at else None,
            }
            for r in rows
        ],
    }
