"""用户对话排障 / 知识问答（SSE 流式）。

POST /api/v1/chat/stream
事件序列：
  start → route → thinking → tool_call/tool_result → evidence → plan
        → approval_required（若 L2）/ verify → report → done
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import Any, AsyncIterator

from fastapi import APIRouter, Depends
from sse_starlette.sse import EventSourceResponse

from app.agent.graph import graph_config, init_checkpointer
from app.api.deps import require_auth
from app.api.metrics import INCIDENTS_TOTAL
from app.db import session_scope
from app.models.orm import Incident
from app.models.schemas import ChatRequest

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["chat"])


def _new_incident_id() -> str:
    return "chat_" + datetime.now(UTC).strftime("%Y%m%d_%H%M%S_") + f"{id(object()):x}"[-6:]


def _sse(event: str, incident_id: str, data: dict[str, Any] | None = None) -> dict[str, str]:
    return {
        "event": event,
        "data": json.dumps(
            {
                "event": event,
                "incident_id": incident_id,
                "data": data or {},
                "ts": datetime.now(UTC).isoformat(),
            },
            ensure_ascii=False,
            default=str,
        ),
    }


async def _create_chat_incident(
    incident_id: str, message: str, hint_service: str | None, mode: str
) -> None:
    async with session_scope() as session:
        session.add(
            Incident(
                id=incident_id,
                fingerprint=f"chat:{incident_id}",
                source="chat",
                title=message[:200],
                severity="info",
                status="running",
                alert_payload={
                    "alerts": [],
                    "hint_service": hint_service,
                    "requested_mode": mode,
                },
            )
        )
    INCIDENTS_TOTAL.labels(source="chat", severity="info").inc()


async def _stream_graph(
    incident_id: str, initial: dict[str, Any]
) -> AsyncIterator[dict[str, str]]:
    """把图的流式事件翻译成 SSE。使用 astream(stream_mode="updates")。"""
    from app.agent.graph import get_graph

    graph = get_graph()
    emitted_evidence = 0
    approval_payload: dict[str, Any] | None = None
    final_state: dict[str, Any] = {}

    yield _sse("start", incident_id, {"message": "开始处理"})

    try:
        async for chunk in graph.astream(
            initial, config=graph_config(incident_id), stream_mode="updates"
        ):
            for node_name, node_out in (chunk or {}).items():
                if not isinstance(node_out, dict):
                    continue
                final_state.update(
                    {k: v for k, v in node_out.items() if k not in ("messages",)}
                )

                if node_name == "router_node":
                    yield _sse("route", incident_id, {"intent": node_out.get("intent")})

                elif node_name == "diagnose_agent_node":
                    evs = node_out.get("evidences") or []
                    while emitted_evidence < len(evs):
                        e = evs[emitted_evidence]
                        yield _sse(
                            "evidence",
                            incident_id,
                            {
                                "index": emitted_evidence + 1,
                                "kind": e.get("kind"),
                                "source": e.get("source"),
                                "summary": e.get("summary"),
                            },
                        )
                        emitted_evidence += 1
                    if node_out.get("root_cause"):
                        yield _sse(
                            "thinking", incident_id, {"root_cause": node_out["root_cause"]}
                        )

                elif node_name == "plan_and_classify_node":
                    plan = node_out.get("remediation_plan") or {}
                    yield _sse(
                        "plan",
                        incident_id,
                        {
                            "need_change": plan.get("need_change"),
                            "action": plan.get("action"),
                            "approval_status": node_out.get("approval_status"),
                        },
                    )

                elif node_name == "human_approval_node":
                    if node_out.get("approval_status") == "pending":
                        approval_payload = {
                            "incident_id": incident_id,
                            "note": "已挂起，等待 /api/v1/approvals/{id} 回调",
                        }
                        yield _sse(
                            "approval_required", incident_id, approval_payload
                        )
                    else:
                        yield _sse(
                            "thinking",
                            incident_id,
                            {"approval_status": node_out.get("approval_status")},
                        )

                elif node_name in ("auto_remediate_node", "execute_and_verify_node"):
                    yield _sse(
                        "tool_result",
                        incident_id,
                        {"verify_result": node_out.get("verify_result")},
                    )

                elif node_name == "verify_and_rollback_node":
                    yield _sse(
                        "verify",
                        incident_id,
                        {"verify_result": node_out.get("verify_result")},
                    )

                elif node_name == "report_node":
                    yield _sse("report", incident_id, {"report_md": node_out.get("final_report")})

                elif node_name == "qa_node":
                    yield _sse("report", incident_id, {"report_md": node_out.get("final_report")})

                elif node_name == "__interrupt__":
                    yield _sse(
                        "approval_required",
                        incident_id,
                        {"raw": str(node_out)[:1000], "note": "L2 审批挂起"},
                    )

    except asyncio.CancelledError:
        log.info("chat stream cancelled for %s", incident_id)
        raise
    except Exception as exc:  # noqa: BLE001
        log.exception("chat stream error: %s", exc)
        yield _sse("error", incident_id, {"error": f"{type(exc).__name__}: {exc}"})

    async with session_scope() as session:
        inc = await session.get(Incident, incident_id)
        status = inc.status if inc else "unknown"
    yield _sse("done", incident_id, {"status": status})


@router.post("/chat/stream")
async def chat_stream(
    req: ChatRequest, _: Any = Depends(require_auth)
) -> EventSourceResponse:
    incident_id = req.incident_id or _new_incident_id()
    await init_checkpointer()
    await _create_chat_incident(incident_id, req.message, req.hint_service, req.mode)

    initial: dict[str, Any] = {
        "incident_id": incident_id,
        "source": "chat",
        "alert_payload": {
            "alerts": [],
            "hint_service": req.hint_service,
            "requested_mode": req.mode,
        },
        "query": req.message,
        "evidences": [],
        "tool_calls_used": 0,
        "approval_status": "auto",
    }

    return EventSourceResponse(_stream_graph(incident_id, initial))


@router.post("/chat")
async def chat_sync(req: ChatRequest, _: Any = Depends(require_auth)) -> dict[str, Any]:
    """同步版（调试用）：一次返回完整结果，不流式。"""
    incident_id = req.incident_id or _new_incident_id()
    await init_checkpointer()
    await _create_chat_incident(incident_id, req.message, req.hint_service, req.mode)

    from app.agent.graph import get_graph

    graph = get_graph()
    final = await graph.ainvoke(
        {
            "incident_id": incident_id,
            "source": "chat",
            "alert_payload": {"alerts": []},
            "query": req.message,
            "evidences": [],
            "tool_calls_used": 0,
            "approval_status": "auto",
        },
        config=graph_config(incident_id),
    )
    return {
        "incident_id": incident_id,
        "intent": final.get("intent"),
        "root_cause": final.get("root_cause"),
        "approval_status": final.get("approval_status"),
        "verify_result": final.get("verify_result"),
        "report_md": final.get("final_report"),
        "evidences": final.get("evidences") or [],
    }
