"""Pydantic 请求/响应模型。"""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


# ══════════════════ 告警入口 ══════════════════
class AlertItem(BaseModel):
    status: Literal["firing", "resolved"]
    labels: dict[str, str] = Field(default_factory=dict)
    annotations: dict[str, str] = Field(default_factory=dict)
    startsAt: str | None = None
    endsAt: str | None = None
    generatorURL: str | None = None
    fingerprint: str | None = None


class AlertmanagerPayload(BaseModel):
    version: str = "4"
    groupKey: str | None = None
    truncatedAlerts: int = 0
    status: Literal["firing", "resolved"] = "firing"
    receiver: str | None = None
    groupLabels: dict[str, str] = Field(default_factory=dict)
    commonLabels: dict[str, str] = Field(default_factory=dict)
    commonAnnotations: dict[str, str] = Field(default_factory=dict)
    externalURL: str | None = None
    alerts: list[AlertItem] = Field(default_factory=list)


class AlertAccepted(BaseModel):
    accepted: int
    deduped: int
    incident_ids: list[str]
    skipped_resolved: int = 0


# ══════════════════ 对话 ══════════════════
class ChatRequest(BaseModel):
    message: str = Field(min_length=1, max_length=8000)
    incident_id: str | None = None
    hint_service: str | None = None
    mode: Literal["auto", "qa", "diagnose"] = "auto"


# ══════════════════ 审批 ══════════════════
class ApprovalRequest(BaseModel):
    decision: Literal["approve", "reject"]
    comment: str | None = Field(default=None, max_length=2000)
    # 刻意不接受 approver 字段覆盖身份（ANALYSIS A4）：身份只从 token/signature 取


class ApprovalResult(BaseModel):
    incident_id: str
    decision: str
    status: str
    message: str


# ══════════════════ 工单 ══════════════════
class EvidenceItem(BaseModel):
    kind: Literal["metric", "log", "network", "rag", "snapshot", "note"]
    source: str
    summary: str
    detail: dict[str, Any] = Field(default_factory=dict)
    timestamp: datetime | None = None


class AuditOut(BaseModel):
    id: int
    step_no: int
    tool_name: str
    risk_level: str
    args_json: dict[str, Any]
    result_summary: str | None
    duration_ms: int
    success: bool
    error: str | None
    created_at: datetime

    model_config = {"from_attributes": True}


class ActionOut(BaseModel):
    id: int
    action_type: str
    risk_level: str
    approval_status: str
    approver: str | None
    verify_passed: bool | None
    rolled_back: bool
    before_snapshot: dict[str, Any]
    verify_detail: dict[str, Any] | None
    executed_at: datetime

    model_config = {"from_attributes": True}


class IncidentSummary(BaseModel):
    id: str
    title: str
    severity: str
    status: str
    risk_level: str | None
    intent: str | None
    source: str = "alert"
    created_at: datetime
    resolved_at: datetime | None
    duration_sec: int | None = None
    tool_calls: int | None = None
    actions: int | None = None

    model_config = {"from_attributes": True}


class IncidentDetail(IncidentSummary):
    fingerprint: str
    alert_payload: dict[str, Any]
    root_cause: str | None
    remediation_plan: dict[str, Any] | None
    report_md: str | None
    kb_exported: bool
    audits: list[AuditOut] = Field(default_factory=list)
    actions: list[ActionOut] = Field(default_factory=list)


class IncidentPage(BaseModel):
    total: int
    items: list[IncidentSummary]


class RollbackResult(BaseModel):
    incident_id: str
    rolled_back_actions: int
    errors: list[str] = Field(default_factory=list)
    message: str


class KbExportResult(BaseModel):
    incident_id: str
    job_id: int
    status: str
    doc_path: str | None = None


# ══════════════════ 指标 ══════════════════
class SelfMetrics(BaseModel):
    incidents_total: int
    incidents_24h: int
    pending_approval: int
    auto_remediated_24h: int
    rollback_24h: int
    avg_mttr_seconds: float | None
    tool_calls_24h: int


# ══════════════════ SSE 事件 ══════════════════
class SSEEvent(BaseModel):
    event: Literal[
        "start", "route", "thinking", "tool_call", "tool_result",
        "evidence", "plan", "approval_required", "verify", "report", "error", "done",
    ]
    incident_id: str
    data: dict[str, Any] = Field(default_factory=dict)
    ts: datetime = Field(default_factory=datetime.utcnow)
