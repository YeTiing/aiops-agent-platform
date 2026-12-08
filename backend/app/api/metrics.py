"""Prometheus 自监控指标。"""

from __future__ import annotations

from prometheus_client import Counter, Gauge, Histogram

# 工单
INCIDENTS_TOTAL = Counter(
    "aiops_incidents_total", "工单总数", ["source", "severity"]
)
INCIDENT_DURATION = Histogram(
    "aiops_incident_duration_seconds",
    "工单处理耗时（秒）",
    buckets=(5, 15, 30, 60, 120, 300, 600, 1800, 3600),
)
INCIDENTS_PENDING_APPROVAL = Gauge(
    "aiops_incidents_pending_approval", "当前待审批工单数"
)

# 工具
TOOL_CALLS = Counter(
    "aiops_tool_calls_total", "工具调用次数", ["tool", "risk", "ok"]
)
TOOL_DURATION = Histogram(
    "aiops_tool_duration_seconds",
    "工具调用耗时",
    ["tool"],
    buckets=(0.1, 0.5, 1, 2, 5, 10, 30),
)

# 自愈
REMEDIATION = Counter(
    "aiops_remediation_total",
    "自愈动作结果",
    ["result", "risk"],  # result: success / rollback / rejected / failed / dry_run
)

# 告警接入
ALERTS_RECEIVED = Counter(
    "aiops_alerts_received_total", "收到的告警数", ["result"]  # accepted/deduped/resolved
)

# RAG
RAG_QUERIES = Counter("aiops_rag_queries_total", "RAG 检索次数", ["rejected"])
