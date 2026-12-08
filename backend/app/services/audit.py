"""审计与工单落库（tool_audit_logs / remediation_actions / incidents）。"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select

from app.db import session_scope
from app.models.orm import Incident, RemediationAction, ToolAuditLog
from app.mcp_servers.registry import ToolResult

log = logging.getLogger(__name__)


async def record_audit(incident_id: str, step_no: int, res: ToolResult) -> None:
    """写审计。args 由 ToolResult 携带（见 registry.invoke_tool 的 args 留存）。"""
    try:
        async with session_scope() as session:
            session.add(
                ToolAuditLog(
                    incident_id=incident_id,
                    step_no=step_no,
                    tool_name=res.tool_name,
                    risk_level=res.risk_level,
                    args_json=getattr(res, "args", None) or {},
                    result_summary=res.summary[:2000] if res.summary else None,
                    result_hash=res.result_hash,
                    duration_ms=res.duration_ms,
                    success=res.ok,
                    error=(res.error or "")[:1000] or None,
                )
            )
    except Exception as exc:  # noqa: BLE001 - 审计失败不能中断排障
        log.error("record_audit failed: %s", exc)


async def record_audit_args(
    incident_id: str, step_no: int, tool_name: str, args: dict[str, Any], res: ToolResult
) -> None:
    try:
        async with session_scope() as session:
            session.add(
                ToolAuditLog(
                    incident_id=incident_id,
                    step_no=step_no,
                    tool_name=tool_name,
                    risk_level=res.risk_level,
                    args_json=args,
                    result_summary=res.summary[:2000] if res.summary else None,
                    result_hash=res.result_hash,
                    duration_ms=res.duration_ms,
                    success=res.ok,
                    error=(res.error or "")[:1000] or None,
                )
            )
    except Exception as exc:  # noqa: BLE001
        log.error("record_audit_args failed: %s", exc)


async def set_incident_fields(incident_id: str, **fields: Any) -> None:
    try:
        async with session_scope() as session:
            inc = await session.get(Incident, incident_id)
            if inc is None:
                return
            for k, v in fields.items():
                if hasattr(inc, k):
                    setattr(inc, k, v)
            inc.updated_at = datetime.now(UTC)
    except Exception as exc:  # noqa: BLE001
        log.error("set_incident_fields failed: %s", exc)


async def record_action(
    *,
    incident_id: str,
    action_type: str,
    risk_level: str,
    before_snapshot: dict[str, Any],
    approval_status: str,
    approver: str | None,
) -> int | None:
    try:
        async with session_scope() as session:
            row = RemediationAction(
                incident_id=incident_id,
                action_type=action_type,
                risk_level=risk_level,
                before_snapshot=before_snapshot,
                approval_status=approval_status,
                approver=approver,
                approved_at=datetime.now(UTC) if approver else None,
                executed_at=datetime.now(UTC),
            )
            session.add(row)
            await session.flush()
            return int(row.id)
    except Exception as exc:  # noqa: BLE001
        log.error("record_action failed: %s", exc)
        return None


async def mark_action_verified(
    incident_id: str, action_id: int | None, passed: bool, detail: dict[str, Any]
) -> None:
    if action_id is None:
        return
    try:
        async with session_scope() as session:
            row = await session.get(RemediationAction, action_id)
            if row is not None:
                row.verify_passed = passed
                row.verify_detail = detail
    except Exception as exc:  # noqa: BLE001
        log.error("mark_action_verified failed: %s", exc)


async def mark_action_rollback(
    incident_id: str, action_id: int | None, error: str | None
) -> None:
    if action_id is None:
        return
    try:
        async with session_scope() as session:
            row = await session.get(RemediationAction, action_id)
            if row is not None:
                row.rolled_back = True
                row.rollback_at = datetime.now(UTC)
                row.rollback_error = (error or "")[:1000] or None
    except Exception as exc:  # noqa: BLE001
        log.error("mark_action_rollback failed: %s", exc)


async def list_actions(incident_id: str) -> list[RemediationAction]:
    async with session_scope() as session:
        rows = (
            await session.execute(
                select(RemediationAction)
                .where(RemediationAction.incident_id == incident_id)
                .order_by(RemediationAction.id)
            )
        ).scalars().all()
        return list(rows)
