"""LangGraph 状态定义（文档 6.1）。"""

from __future__ import annotations

from typing import Annotated, Any, Literal, TypedDict

from langgraph.graph.message import add_messages


class IncidentState(TypedDict, total=False):
    # ── 身份 ──
    incident_id: str
    source: Literal["alert", "chat"]
    alert_payload: dict[str, Any]

    # ── 路由 ──
    intent: Literal["qa", "diagnose"]
    query: str

    # ── 对话 ──
    messages: Annotated[list, add_messages]

    # ── 诊断 ──
    evidences: list[dict[str, Any]]
    tool_calls_used: int
    root_cause: str

    # ── 处置 ──
    remediation_plan: dict[str, Any] | None
    snapshot: dict[str, Any] | None
    approval_status: Literal["auto", "pending", "approved", "rejected", "timeout"]
    approval_decision: dict[str, Any] | None

    # ── 结果 ──
    verify_result: dict[str, Any] | None
    final_report: str
    error: str | None


INTENT_ALERT = "diagnose"
