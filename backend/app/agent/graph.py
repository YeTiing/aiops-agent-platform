"""LangGraph 编排 + Checkpointer（文档 6.2）。

关键点（ANALYSIS B2）：
- thread_id 固定等于 incident_id，审批回调才能在另一个进程 resume。
- checkpointer：prod 用 AsyncPostgresSaver（服务重启审批不丢）；
  dev 用 AsyncSqliteSaver（同样持久化，无需 Docker）。
- recursion_limit=20（不是文档写的 8），真正的成本闸门是"工具调用次数 ≤ 8"。
"""

from __future__ import annotations

import logging
from typing import Any

from langgraph.graph import END, START, StateGraph

from app.agent import nodes
from app.agent.state import IncidentState
from app.config import settings

log = logging.getLogger(__name__)

_checkpointer: Any = None
_checkpointer_ctx: Any = None
_graph: Any = None


ROUTE_QA = "qa"
ROUTE_DIAGNOSE = "diagnose"


def _route_after_router(state: IncidentState) -> str:
    return "qa_node" if state.get("intent") == "qa" else "diagnose_agent_node"


def _route_after_plan(state: IncidentState) -> str:
    plan = state.get("remediation_plan") or {}
    if not plan.get("need_change") or not (plan.get("action") or {}).get("tool"):
        return "report_node"
    status = state.get("approval_status")
    if status == "pending":
        return "human_approval_node"
    return "auto_remediate_node"


def _route_after_approval(state: IncidentState) -> str:
    return (
        "execute_and_verify_node"
        if state.get("approval_status") == "approved"
        else "report_node"
    )


def _route_after_execute(state: IncidentState) -> str:
    verify = state.get("verify_result") or {}
    return "verify_and_rollback_node" if verify.get("executed") else "report_node"


def build_graph(checkpointer: Any = None) -> Any:
    g = StateGraph(IncidentState)

    g.add_node("router_node", nodes.router_node)
    g.add_node("qa_node", nodes.qa_node)
    g.add_node("diagnose_agent_node", nodes.diagnose_agent_node)
    g.add_node("plan_and_classify_node", nodes.plan_and_classify_node)
    g.add_node("human_approval_node", nodes.human_approval_node)
    g.add_node("auto_remediate_node", nodes.auto_remediate_node)
    g.add_node("execute_and_verify_node", nodes.execute_and_verify_node)
    g.add_node("verify_and_rollback_node", nodes.verify_and_rollback_node)
    g.add_node("report_node", nodes.report_node)

    g.add_edge(START, "router_node")
    g.add_conditional_edges(
        "router_node",
        _route_after_router,
        {"qa_node": "qa_node", "diagnose_agent_node": "diagnose_agent_node"},
    )
    g.add_edge("qa_node", END)
    g.add_edge("diagnose_agent_node", "plan_and_classify_node")

    g.add_conditional_edges(
        "plan_and_classify_node",
        _route_after_plan,
        {
            "report_node": "report_node",
            "human_approval_node": "human_approval_node",
            "auto_remediate_node": "auto_remediate_node",
        },
    )
    g.add_conditional_edges(
        "human_approval_node",
        _route_after_approval,
        {"execute_and_verify_node": "execute_and_verify_node", "report_node": "report_node"},
    )
    g.add_conditional_edges(
        "auto_remediate_node",
        _route_after_execute,
        {"verify_and_rollback_node": "verify_and_rollback_node", "report_node": "report_node"},
    )
    g.add_conditional_edges(
        "execute_and_verify_node",
        _route_after_execute,
        {"verify_and_rollback_node": "verify_and_rollback_node", "report_node": "report_node"},
    )
    g.add_edge("verify_and_rollback_node", "report_node")
    g.add_edge("report_node", END)

    return g.compile(checkpointer=checkpointer)


async def init_checkpointer() -> None:
    """初始化 checkpointer。prod=Postgres，dev=SQLite。"""
    global _checkpointer, _checkpointer_ctx, _graph

    if _checkpointer is not None:
        return

    if settings.is_prod:
        from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

        pg_dsn = settings.postgres_dsn.replace("postgresql+asyncpg://", "postgresql://")
        _checkpointer_ctx = AsyncPostgresSaver.from_conn_string(pg_dsn)
        _checkpointer = await _checkpointer_ctx.__aenter__()
        await _checkpointer.setup()
        log.info("checkpointer: postgres")
    else:
        import aiosqlite
        from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

        path = settings.sqlite_path.replace(".db", "_checkpoint.db")
        import os

        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        _checkpointer_ctx = AsyncSqliteSaver.from_conn_string(path)
        _checkpointer = await _checkpointer_ctx.__aenter__()
        await _checkpointer.setup()
        log.info("checkpointer: sqlite (%s)", path)

    _graph = build_graph(_checkpointer)


def get_graph() -> Any:
    if _graph is None:
        # 未初始化时用无 checkpointer 的图（仅用于单元测试）
        return build_graph(None)
    return _graph


async def close_checkpointer() -> None:
    global _checkpointer, _checkpointer_ctx, _graph
    if _checkpointer_ctx is not None:
        try:
            await _checkpointer_ctx.__aexit__(None, None, None)
        except Exception as exc:  # noqa: BLE001
            log.warning("close checkpointer failed: %s", exc)
    _checkpointer = None
    _checkpointer_ctx = None
    _graph = None


def graph_config(incident_id: str) -> dict[str, Any]:
    """thread_id = incident_id（必须固定，否则跨进程无法 resume）。"""
    return {
        "configurable": {"thread_id": incident_id},
        "recursion_limit": settings.recursion_limit,
    }
