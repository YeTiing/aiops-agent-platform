"""飞书审批回调：POST /api/v1/lark/callback

飞书卡片按钮点击后会 POST 到这里，body 形如：
    {
      "challenge": "...",                     # 首次配置 URL 校验
      "header": {"event_type": "card.action.trigger"},
      "event": {"action": {"value": {"incident_id": "...", "decision": "approve"}},
                "operator": {"open_id": "ou_xxx"}}
    }

安全：
- 必须校验 X-Lark-Signature（HMAC-SHA256 over timestamp+nonce+body）+ 5 分钟防重放。
  这个函数此前定义了但**从未被调用**，等于签名校验形同虚设。
- 审批人身份取自 event.operator.open_id，不信任 value 里可能被篡改的字段。
- 未配置 LARK_SIGN_SECRET 时拒绝处理（生产必须配）。
"""

from __future__ import annotations

import json
import logging
from typing import Any

from fastapi import APIRouter, Header, HTTPException, Request
from sqlalchemy import select

from app.config import settings
from app.services.notifier import verify_lark_signature

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/v1", tags=["lark"])


@router.post("/lark/callback")
async def lark_callback(
    request: Request,
    x_lark_request_timestamp: str | None = Header(default=None, alias="X-Lark-Request-Timestamp"),
    x_lark_request_nonce: str | None = Header(default=None, alias="X-Lark-Request-Nonce"),
    x_lark_signature: str | None = Header(default=None, alias="X-Lark-Signature"),
) -> dict[str, Any]:
    raw = await request.body()

    # ── 签名校验（必须）──
    if not settings.lark_sign_secret:
        log.error("LARK_SIGN_SECRET 未配置，拒绝处理飞书回调")
        raise HTTPException(status_code=503, detail="服务端未配置签名密钥，拒绝处理")

    if not verify_lark_signature(
        x_lark_request_timestamp, x_lark_request_nonce, raw, x_lark_signature
    ):
        log.warning("飞书回调签名校验失败")
        raise HTTPException(status_code=403, detail="签名校验失败")

    try:
        body = json.loads(raw or b"{}")
    except json.JSONDecodeError:
        raise HTTPException(status_code=400, detail="无效 JSON") from None

    # ── URL 校验握手 ──
    if "challenge" in body:
        return {"challenge": body["challenge"]}

    event = body.get("event") or {}
    action = event.get("action") or {}
    value = action.get("value") or {}
    incident_id = str(value.get("incident_id") or "")
    decision = str(value.get("decision") or "")

    # 审批人身份只从 operator 取，不信 value
    operator = event.get("operator") or {}
    approver = str(operator.get("open_id") or operator.get("user_id") or "")
    principal = f"lark:{approver}" if approver else "lark:unknown"

    if not incident_id or decision not in ("approve", "reject"):
        raise HTTPException(status_code=400, detail="缺少 incident_id 或 decision 非法")

    # ── 权限：open_id 必须在 approvers 表里且有 L2 权限 ──
    allowed = await _check_l2_permission(principal)
    if not allowed:
        log.warning("飞书审批被拒绝：%s 无 L2 权限", principal)
        return {
            "toast": {
                "type": "error",
                "content": f"无审批权限（{principal}），请到控制台处理",
            }
        }

    # ── 复用与控制台相同的审批路径 ──
    result = await _apply_decision(incident_id, decision, principal)
    if result.get("error"):
        return {"toast": {"type": "error", "content": result["error"]}}

    verb = "已批准" if decision == "approve" else "已拒绝"
    return {
        "toast": {"type": "success", "content": f"{incident_id} {verb}"},
        "card": {
            "type": "raw",
            "data": {
                "header": {
                    "title": {"tag": "plain_text", "content": f"{verb}：{incident_id}"},
                    "template": "green" if decision == "approve" else "grey",
                },
                "elements": [
                    {
                        "tag": "div",
                        "text": {
                            "tag": "lark_md",
                            "content": f"审批人：{principal}\n状态：{result.get('status')}",
                        },
                    }
                ],
            },
        },
    }


async def _check_l2_permission(principal: str) -> bool:
    """open_id 必须在 approvers 表且 can_approve_l2=True。

    表为空时（全新部署）退化为只允许 console:admin，
    避免"飞书点了按钮但没人有权限"的死路。
    """
    from app.db import session_scope
    from app.models.orm import Approver

    async with session_scope() as session:
        row = (
            await session.execute(
                select(Approver).where(
                    Approver.principal == principal, Approver.active.is_(True)
                )
            )
        ).scalars().first()
        if row is not None:
            return bool(row.can_approve_l2)

        # principal 可能是裸 open_id（表里存的是 lark:ou_xxx），再试一次
        if not principal.startswith("lark:"):
            row2 = (
                await session.execute(
                    select(Approver).where(
                        Approver.principal == f"lark:{principal}",
                        Approver.active.is_(True),
                    )
                )
            ).scalars().first()
            if row2 is not None:
                return bool(row2.can_approve_l2)
    return False


async def _apply_decision(
    incident_id: str, decision: str, principal: str
) -> dict[str, Any]:
    """与 POST /api/v1/approvals/{id} 等价的审批逻辑。"""
    import asyncio
    from datetime import UTC, datetime

    from langgraph.types import Command

    from app.agent.graph import get_graph, graph_config, init_checkpointer
    from app.db import session_scope
    from app.models.orm import Incident, RemediationAction

    async with session_scope() as session:
        inc = await session.get(Incident, incident_id)
        if inc is None:
            return {"error": "工单不存在"}
        if inc.status != "pending_approval":
            return {"error": f"工单当前状态为 {inc.status}，不处于待审批"}

        inc.status = "approved" if decision == "approve" else "rejected"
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
            a.approval_status = "approved" if decision == "approve" else "rejected"
            a.approver = principal
            a.approved_at = datetime.now(UTC)

    payload = {
        "decision": decision,
        "comment": "飞书卡片审批",
        "approver": principal,
        "decided_at": datetime.now(UTC).isoformat(),
    }

    try:
        await init_checkpointer()
        await asyncio.wait_for(
            get_graph().ainvoke(
                Command(resume=payload), config=graph_config(incident_id)
            ),
            timeout=600,
        )
    except TimeoutError:
        return {"error": "恢复执行超时"}
    except Exception as exc:  # noqa: BLE001
        log.exception("lark approve resume failed for %s", incident_id)
        return {"error": f"恢复执行失败: {type(exc).__name__}"}

    async with session_scope() as session:
        inc = await session.get(Incident, incident_id)
        status = inc.status if inc else "unknown"
    return {"status": status}
