"""通知：飞书 / 企微 卡片（审批卡 + 结论卡）。

ANALYSIS A4：审批身份不信卡片回传的 approver，卡片只带 incident_id，
真正的审批走 /api/v1/approvals/{incident_id}，身份由 token/signature 决定。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import time
from typing import Any

import httpx

from app.config import settings

log = logging.getLogger(__name__)


def _severity_emoji(sev: str) -> str:
    return {
        "fatal": "🟥",
        "critical": "🟧",
        "warning": "🟨",
        "info": "🟦",
    }.get(sev, "⬜")


def _severity_color(sev: str) -> str:
    return {
        "fatal": "red",
        "critical": "orange",
        "warning": "yellow",
        "info": "blue",
    }.get(sev, "grey")


# ══════════════════ 飞书卡片 ══════════════════
def build_approval_card(payload: dict[str, Any]) -> dict[str, Any]:
    action = payload.get("action") or {}
    incident_id = payload.get("incident_id", "")
    elements: list[dict[str, Any]] = [
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": (
                    f"**工单**：`{incident_id}`\n"
                    f"**风险等级**：L2（高危变更，需人工审批）\n"
                    f"**根因**：{payload.get('root_cause') or '（未给出）'}"
                ),
            },
        },
        {"tag": "hr"},
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": (
                    f"**将执行动作**：`{action.get('tool')}`\n"
                    f"**参数**：`{action.get('args')}`\n"
                    f"**影响面**：{action.get('impact') or '-'}\n"
                    f"**预期结果**：{action.get('expected_outcome') or '-'}"
                ),
            },
        },
        {"tag": "hr"},
        {
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": f"**证据链**：\n{payload.get('evidence_digest') or '（无）'}",
            },
        },
        # 审批按钮：value 里带 incident_id + decision，回调端据此走
        # /api/v1/lark/callback（需校验签名），再内部调用审批逻辑。
        {
            "tag": "action",
            "actions": [
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "批准执行"},
                    "type": "primary",
                    "value": {"incident_id": incident_id, "decision": "approve"},
                },
                {
                    "tag": "button",
                    "text": {"tag": "plain_text", "content": "拒绝"},
                    "type": "danger",
                    "value": {"incident_id": incident_id, "decision": "reject"},
                },
            ],
        },
        {
            "tag": "note",
            "elements": [
                {
                    "tag": "plain_text",
                    "content": (
                        f"{payload.get('timeout_minutes', 15)} 分钟内未审批将自动拒绝。"
                        "若按钮无响应，请到控制台工单详情页审批。"
                    ),
                }
            ],
        },
    ]

    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {"tag": "plain_text", "content": "⚠️ AIOps 高危变更待审批"},
                "template": "orange",
            },
            "elements": elements,
        },
    }


def build_summary_card(
    *, incident_id: str, title: str, severity: str, root_cause: str, report: str, status: str
) -> dict[str, Any]:
    status_text = {
        "resolved": "✅ 已自愈/已解决",
        "rolled_back": "↩️ 已自动回滚",
        "failed": "❌ 处置失败",
        "rejected": "🚫 审批被拒绝",
        "timeout": "⏰ 审批超时",
    }.get(status, status)

    return {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "title": {
                    "tag": "plain_text",
                    "content": f"{_severity_emoji(severity)} {status_text}",
                },
                "template": _severity_color(severity),
            },
            "elements": [
                {
                    "tag": "div",
                    "text": {
                        "tag": "lark_md",
                        "content": (
                            f"**工单**：`{incident_id}`\n"
                            f"**标题**：{title}\n"
                            f"**根因**：{root_cause or '-'}"
                        ),
                    },
                },
                {"tag": "hr"},
                {
                    "tag": "div",
                    "text": {"tag": "lark_md", "content": report[:2500]},
                },
            ],
        },
    }


async def _post(url: str, body: dict[str, Any]) -> bool:
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(10)) as client:
            resp = await client.post(url, json=body)
        if resp.status_code != 200:
            log.warning("notify failed %s: %s %s", url[:40], resp.status_code, resp.text[:200])
            return False
        data = resp.json() if resp.content else {}
        code = data.get("code", data.get("errcode", 0))
        if code not in (0, None):
            log.warning("notify rejected: %s", data)
            return False
        return True
    except Exception as exc:  # noqa: BLE001
        log.warning("notify exception: %s", exc)
        return False


async def send_lark(body: dict[str, Any]) -> bool:
    if not settings.lark_webhook:
        log.debug("LARK_WEBHOOK 未配置，跳过通知")
        return False
    return await _post(settings.lark_webhook, body)


async def send_wecom(body: dict[str, Any]) -> bool:
    """企微 markdown 消息（企微不支持飞书卡片结构，降级为文本）。"""
    if not settings.wecom_webhook:
        return False
    card = body.get("card") or {}
    title = (card.get("header") or {}).get("title", {}).get("content", "AIOps 通知")
    els = card.get("elements") or []
    lines = [f"## {title}"]
    for e in els:
        txt = ((e.get("text") or {}).get("content")) or ""
        if txt:
            lines.append(txt)
    payload = {"msgtype": "markdown", "markdown": {"content": "\n\n".join(lines)[:3800]}}
    return await _post(settings.wecom_webhook, payload)


async def notify_approval_needed(payload: dict[str, Any]) -> None:
    card = build_approval_card(payload)
    await send_lark(card)
    await send_wecom(card)


async def notify_summary(
    *, incident_id: str, title: str, severity: str, root_cause: str, report: str, status: str
) -> None:
    card = build_summary_card(
        incident_id=incident_id,
        title=title,
        severity=severity,
        root_cause=root_cause,
        report=report,
        status=status,
    )
    await send_lark(card)
    await send_wecom(card)


# ══════════════════ 飞书签名校验 ══════════════════
def compute_lark_signature(
    timestamp: str, nonce: str, body: bytes, secret: str
) -> str:
    """飞书回调签名：base64(hmac_sha256(key=secret, msg=timestamp+nonce+body))。"""
    to_sign = (timestamp + nonce).encode("utf-8") + body
    digest = hmac.new(secret.encode("utf-8"), to_sign, hashlib.sha256).digest()
    return base64.b64encode(digest).decode("utf-8")


def verify_lark_signature(
    timestamp: str | None,
    nonce: str | None,
    body: bytes,
    signature: str | None,
    secret: str | None = None,
) -> bool:
    """校验飞书回调签名 + 5 分钟防重放。

    secret 为空 → 视为未配置签名校验（仅 dev 允许；生产必须在 .env 里配 LARK_SIGN_SECRET）。
    """
    secret = secret if secret is not None else settings.lark_sign_secret
    if not secret:
        return True
    if not timestamp or not signature:
        return False
    try:
        ts_int = int(timestamp)
    except (TypeError, ValueError):
        return False
    if abs(time.time() - ts_int) > 300:
        return False

    expected = compute_lark_signature(timestamp, nonce or "", body, secret)
    return hmac.compare_digest(expected, signature)
