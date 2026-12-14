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


async def _resume_with_error_handling(incident_id: str, decision: dict[str, Any]) -> None:
    try:
        await asyncio.wait_for(_resume(incident_id, decision), timeout=600)
    except Exception as exc:  # noqa: BLE001
        log.exception("background resume failed for %s", incident_id)
        async with session_scope() as session:
            inc = await session.get(Incident, incident_id)
            if inc is not None:
                inc.status = "failed"
                inc.report_md = (inc.report_md or "") + f"\n[审批恢复失败] {exc}"[:400]


@router.post("/approvals/{incident_id}", response_model=ApprovalResult)
async def approve_incident(
    incident_id: str,
    req: ApprovalRequest,
    background: bool = False,
    principal: Principal = Depends(require_approver),
) -> ApprovalResult:
    from sqlalchemy import update

    now = datetime.now(UTC)
    target_status = "approved" if req.decision == "approve" else "rejected"

    # 真正的原子乐观锁：单条条件 UPDATE 抢占 pending_approval，彻底消除并发重复审批 TOCTOU
    async with session_scope() as session:
        upd = await session.execute(
            update(Incident)
            .where(Incident.id == incident_id, Incident.status == "pending_approval")
            .values(status=target_status, updated_at=now)
        )
        if (upd.rowcount or 0) == 0:
            inc = await session.get(Incident, incident_id)
            if inc is None:
                raise HTTPException(status_code=404, detail="工单不存在")
            raise HTTPException(
                status_code=409,
                detail=f"工单当前状态为 {inc.status}，不处于待审批",
            )

        await session.execute(
            update(RemediationAction)
            .where(
                RemediationAction.incident_id == incident_id,
                RemediationAction.approval_status == "pending",
            )
            .values(
                approval_status=target_status,
                approver=principal.name,
                approved_at=now,
            )
        )

    decision = {
        "decision": req.decision,
        "comment": req.comment,
        "approver": principal.name,
        "decided_at": now.isoformat(),
    }

    if background:
        asyncio.create_task(_resume_with_error_handling(incident_id, decision))
        return ApprovalResult(
            incident_id=incident_id,
            decision=req.decision,
            status=target_status,
            message=(
                "已批准，正在后台异步执行并复检"
                if req.decision == "approve"
                else "已拒绝，正在后台生成排障报告"
            ),
        )

    try:
        await asyncio.wait_for(_resume(incident_id, decision), timeout=600)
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
