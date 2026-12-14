"""回归测试：针对代码审计发现的缺陷与并发边界条件。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import ASGITransport

from app.agent.graph import _route_after_execute
from app.agent.verifier import rollback_action
from app.db import session_scope
from app.main import app
from app.models.orm import Incident


async def test_rollback_purge_archive_logs_restores_files(tmp_path: Path) -> None:
    """回归：verifier.rollback_action 曾因局部 import os 遮蔽全局 os 触发 UnboundLocalError。"""
    target_dir = tmp_path / "logs"
    quarantine_dir = tmp_path / ".aiops_quarantine"
    target_dir.mkdir()
    quarantine_dir.mkdir()

    archived = quarantine_dir / "app-2026-01-01.log.gz"
    archived.write_text("archived log content", encoding="utf-8")

    res = await rollback_action(
        "purge_archive_logs",
        {"path": str(target_dir)},
        {"mode": "quarantine", "payload": {"quarantine_dir": str(quarantine_dir)}},
    )

    assert res["ok"] is True
    assert res["restored"] == 1
    assert (target_dir / "app-2026-01-01.log.gz").exists()
    assert not archived.exists()


async def test_concurrent_approval_only_one_wins(clean_db, monkeypatch) -> None:
    """回归：并发重复审批同一 pending_approval 工单，原子乐观锁必须保证仅 1 次成功、其余 409。"""
    from app.api import approvals

    resume_calls = 0

    async def fake_resume(incident_id: str, decision: dict[str, Any]) -> dict[str, Any]:
        nonlocal resume_calls
        resume_calls += 1
        await asyncio.sleep(0.05)
        return {"ok": True}

    monkeypatch.setattr(approvals, "_resume", fake_resume)

    async with session_scope() as session:
        session.add(
            Incident(
                id="inc_race_001",
                fingerprint="fp_race_001",
                source="alert",
                title="race test",
                severity="critical",
                status="pending_approval",
                alert_payload={},
            )
        )

    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        responses = await asyncio.gather(
            client.post(
                "/api/v1/approvals/inc_race_001",
                json={"decision": "approve", "comment": "req1"},
            ),
            client.post(
                "/api/v1/approvals/inc_race_001",
                json={"decision": "approve", "comment": "req2"},
            ),
            client.post(
                "/api/v1/approvals/inc_race_001",
                json={"decision": "approve", "comment": "req3"},
            ),
        )

    statuses = sorted(r.status_code for r in responses)
    assert statuses == [200, 409, 409], f"期望恰好 1 个 200 和 2 个 409，实际 {statuses}"
    assert resume_calls == 1


async def test_approval_background_mode_returns_immediately(clean_db, monkeypatch) -> None:
    """优化：background=true 时审批接口立即返回，不阻塞在 45s 冷却复检上。"""
    from app.api import approvals

    started = asyncio.Event()

    async def slow_resume(incident_id: str, decision: dict[str, Any]) -> dict[str, Any]:
        started.set()
        await asyncio.sleep(0.05)
        return {"ok": True}

    monkeypatch.setattr(approvals, "_resume", slow_resume)

    async with session_scope() as session:
        session.add(
            Incident(
                id="inc_bg_001",
                fingerprint="fp_bg_001",
                source="alert",
                title="bg test",
                severity="critical",
                status="pending_approval",
                alert_payload={},
            )
        )

    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        r = await client.post(
            "/api/v1/approvals/inc_bg_001?background=true",
            json={"decision": "approve", "comment": "async"},
        )

    assert r.status_code == 200
    body = r.json()
    assert body["status"] == "approved"
    assert "后台" in body["message"]
    await asyncio.wait_for(started.wait(), timeout=2.0)


def test_route_after_execute_skips_verify_when_not_executed() -> None:
    assert _route_after_execute({"verify_result": {"executed": False}}) == "report_node"
    assert _route_after_execute({"verify_result": {"executed": True}}) == "verify_and_rollback_node"
    assert _route_after_execute({}) == "report_node"
