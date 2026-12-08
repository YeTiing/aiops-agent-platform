"""审批超时回收（文档 5.1：L2 审批 15 分钟未处理默认自动拒绝）。

为什么必须有：L2 动作挂起后，如果没人审批，工单会永远停在
`pending_approval`，占着队列、污染 MTTR、且让人误以为"还在等人处理"。
文档明确要求"超时 15 分钟未审批默认自动拒绝，拒绝后仅保留排障报告"。

实现为后台巡检：定期扫描 pending 工单，超过 TTL 的走与 /approvals 相同的
resume 路径（Command(resume={"decision": "timeout"})），确保状态机一致。
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import select

from app.config import settings
from app.db import session_scope
from app.models.orm import Incident, RemediationAction

log = logging.getLogger(__name__)


async def expire_pending_approvals() -> int:
    """扫描并拒绝超时未审批的工单。返回处理数量。"""
    ttl = timedelta(minutes=settings.approval_timeout_minutes)
    deadline = datetime.now(UTC) - ttl

    async with session_scope() as session:
        rows = (
            await session.execute(
                select(Incident).where(Incident.status == "pending_approval")
            )
        ).scalars().all()

    expired: list[str] = []
    for inc in rows:
        created = inc.created_at
        if created is None:
            continue
        # SQLite 读回可能是 naive，统一补 UTC
        if created.tzinfo is None:
            created = created.replace(tzinfo=UTC)
        if created <= deadline:
            expired.append(inc.id)

    if not expired:
        return 0

    handled = 0
    for incident_id in expired:
        try:
            await _reject_timeout(incident_id)
            handled += 1
            log.warning(
                "approval timeout (>%dm), auto-rejected: %s",
                settings.approval_timeout_minutes,
                incident_id,
            )
        except Exception as exc:  # noqa: BLE001 - 单个失败不影响其它工单
            log.error("expire approval failed for %s: %s", incident_id, exc)
    return handled


async def _reject_timeout(incident_id: str) -> None:
    """把超时工单走正常 resume 路径收尾，保证与人工拒绝行为一致。"""
    from langgraph.types import Command

    from app.agent.graph import get_graph, graph_config, init_checkpointer

    # 先落状态，防止同一工单被并发处理
    async with session_scope() as session:
        inc = await session.get(Incident, incident_id)
        if inc is None or inc.status != "pending_approval":
            return
        inc.status = "timeout"
        inc.updated_at = datetime.now(UTC)

        actions = (
            await session.execute(
                select(RemediationAction).where(
                    RemediationAction.incident_id == incident_id,
                    RemediationAction.approval_status == "pending",
                )
            )
        ).scalars().all()
        for a in actions:
            a.approval_status = "timeout"
            a.approver = "system:timeout"

    await init_checkpointer()
    graph = get_graph()
    decision = {
        "decision": "reject",
        "comment": f"审批超时（>{settings.approval_timeout_minutes} 分钟），系统自动拒绝",
        "approver": "system:timeout",
        "reason": "timeout",
        "decided_at": datetime.now(UTC).isoformat(),
    }
    await asyncio.wait_for(
        graph.ainvoke(Command(resume=decision), config=graph_config(incident_id)),
        timeout=120,
    )

    # 图按"拒绝"分支走到 report_node 会把状态写成 rejected；
    # 这里保留 timeout 以便与人工拒绝区分（排障时"没人看"和"看了不同意"是两回事）
    async with session_scope() as session:
        inc = await session.get(Incident, incident_id)
        if inc is not None and inc.status == "rejected":
            inc.status = "timeout"
            inc.updated_at = datetime.now(UTC)


async def approval_sweeper(stop: asyncio.Event, interval_seconds: int = 60) -> None:
    """后台巡检循环。由 lifespan 启动，关闭时通过 stop 事件退出。"""
    log.info(
        "approval sweeper started (ttl=%dm, interval=%ds)",
        settings.approval_timeout_minutes,
        interval_seconds,
    )
    while not stop.is_set():
        try:
            await asyncio.wait_for(stop.wait(), timeout=interval_seconds)
            break  # stop 被置位
        except TimeoutError:
            pass
        try:
            n = await expire_pending_approvals()
            if n:
                log.info("sweeper expired %d pending approvals", n)
        except Exception as exc:  # noqa: BLE001
            log.error("approval sweeper error: %s", exc)
