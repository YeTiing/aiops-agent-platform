"""飞书审批回调与清理项的回归测试。

对应本轮自查发现：
- verify_lark_signature 定义了但从未被调用（安全缺口）
- 飞书卡片没有审批按钮（只有展示，无法回传决策）
- 告警规则依赖 WSL 重复挂载导致重复告警
- 占位探针目标造成持续误报
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

import pytest
from httpx import ASGITransport, AsyncClient

from app.config import settings
from app.mcp_servers import load_all_tools


def setup_module() -> None:
    load_all_tools()


def _sign(secret: str, ts: str, nonce: str, body: bytes) -> str:
    msg = (ts + nonce).encode() + body
    return base64.b64encode(hmac.new(secret.encode(), msg, hashlib.sha256).digest()).decode()


@pytest.fixture
async def client(clean_db):
    from app.agent.graph import close_checkpointer, init_checkpointer
    from app.main import app

    await init_checkpointer()
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as c:
        yield c
    await close_checkpointer()


# ══════════════════ 签名校验 ══════════════════
def test_lark_signature_roundtrip() -> None:
    """正确签名应通过，错误签名应失败。"""
    from app.services.notifier import compute_lark_signature, verify_lark_signature

    secret = "test-secret"
    ts = str(int(time.time()))
    nonce = "abc123"
    body = b'{"hello":"world"}'

    sig = compute_lark_signature(ts, nonce, body, secret)
    assert verify_lark_signature(ts, nonce, body, sig, secret) is True
    assert verify_lark_signature(ts, nonce, b'{"tampered":1}', sig, secret) is False
    assert verify_lark_signature(ts, nonce, body, "wrong-sig", secret) is False


def test_lark_signature_rejects_replay() -> None:
    """超过 5 分钟的时间戳必须拒绝（防重放）。"""
    from app.services.notifier import compute_lark_signature, verify_lark_signature

    secret = "s"
    old_ts = str(int(time.time()) - 600)  # 10 分钟前
    nonce = "n"
    body = b"{}"
    sig = compute_lark_signature(old_ts, nonce, body, secret)
    assert verify_lark_signature(old_ts, nonce, body, sig, secret) is False


# ══════════════════ 回调端点 ══════════════════
async def test_lark_callback_requires_secret(client, monkeypatch) -> None:
    """未配置 LARK_SIGN_SECRET 时必须拒绝，不能放行。"""
    monkeypatch.setattr(settings, "lark_sign_secret", "")
    r = await client.post("/api/v1/lark/callback", json={"challenge": "x"})
    assert r.status_code == 503


async def test_lark_callback_challenge(client, monkeypatch) -> None:
    """URL 校验握手：正确签名时原样返回 challenge。"""
    secret = "test-secret"
    monkeypatch.setattr(settings, "lark_sign_secret", secret)

    body = json.dumps({"challenge": "abc-123"}).encode()
    ts = str(int(time.time()))
    nonce = "n1"
    sig = _sign(secret, ts, nonce, body)

    r = await client.post(
        "/api/v1/lark/callback",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Lark-Request-Timestamp": ts,
            "X-Lark-Request-Nonce": nonce,
            "X-Lark-Signature": sig,
        },
    )
    assert r.status_code == 200
    assert r.json()["challenge"] == "abc-123"


async def test_lark_callback_rejects_bad_signature(client, monkeypatch) -> None:
    monkeypatch.setattr(settings, "lark_sign_secret", "test-secret")
    body = json.dumps({"challenge": "x"}).encode()
    r = await client.post(
        "/api/v1/lark/callback",
        content=body,
        headers={
            "X-Lark-Request-Timestamp": str(int(time.time())),
            "X-Lark-Request-Nonce": "n",
            "X-Lark-Signature": "obviously-wrong",
        },
    )
    assert r.status_code == 403


async def test_lark_callback_rejects_unauthorized_operator(client, monkeypatch) -> None:
    """operator 不在 approvers 表 → 返回 toast 错误，不改工单状态。"""
    from app.db import session_scope
    from app.models.orm import Incident

    secret = "test-secret"
    monkeypatch.setattr(settings, "lark_sign_secret", secret)

    async with session_scope() as s:
        s.add(
            Incident(
                id="lark_perm_test",
                fingerprint="fp",
                source="alert",
                title="t",
                severity="critical",
                status="pending_approval",
                alert_payload={},
            )
        )

    body = json.dumps(
        {
            "header": {"event_type": "card.action.trigger"},
            "event": {
                "action": {"value": {"incident_id": "lark_perm_test", "decision": "approve"}},
                "operator": {"open_id": "ou_unauthorized"},
            },
        }
    ).encode()
    ts = str(int(time.time()))
    nonce = "n"
    sig = _sign(secret, ts, nonce, body)

    r = await client.post(
        "/api/v1/lark/callback",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Lark-Request-Timestamp": ts,
            "X-Lark-Request-Nonce": nonce,
            "X-Lark-Signature": sig,
        },
    )
    assert r.status_code == 200
    data = r.json()
    assert data.get("toast", {}).get("type") == "error"
    assert "权限" in data["toast"]["content"]

    # 工单状态不能被改
    async with session_scope() as s:
        inc = await s.get(Incident, "lark_perm_test")
        assert inc is not None and inc.status == "pending_approval"


async def test_lark_callback_rejects_non_pending(client, monkeypatch) -> None:
    """已解决的工单不能再被飞书按钮审批。"""
    from app.db import session_scope
    from app.models.orm import Approver, Incident

    secret = "test-secret"
    monkeypatch.setattr(settings, "lark_sign_secret", secret)

    async with session_scope() as s:
        s.add(
            Approver(
                principal="lark:ou_ok",
                display_name="审批人",
                role="approver",
                can_approve_l2=True,
            )
        )
        s.add(
            Incident(
                id="lark_done",
                fingerprint="fp2",
                source="alert",
                title="t",
                severity="critical",
                status="resolved",
                alert_payload={},
            )
        )

    body = json.dumps(
        {
            "event": {
                "action": {"value": {"incident_id": "lark_done", "decision": "approve"}},
                "operator": {"open_id": "ou_ok"},
            }
        }
    ).encode()
    ts = str(int(time.time()))
    nonce = "n"
    sig = _sign(secret, ts, nonce, body)

    r = await client.post(
        "/api/v1/lark/callback",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Lark-Request-Timestamp": ts,
            "X-Lark-Request-Nonce": nonce,
            "X-Lark-Signature": sig,
        },
    )
    assert r.status_code == 200
    assert r.json().get("toast", {}).get("type") == "error"


# ══════════════════ 卡片按钮 ══════════════════
def test_approval_card_has_buttons() -> None:
    """审批卡片必须带可点击按钮——否则飞书只能通知、无法回传决策。"""
    from app.services.notifier import build_approval_card

    card = build_approval_card(
        {
            "incident_id": "inc_123",
            "root_cause": "测试根因",
            "action": {"tool": "restart_container", "args": {}, "impact": "秒级中断"},
            "evidence_digest": "[E1] 测试",
            "timeout_minutes": 15,
        }
    )

    elements = card["card"]["elements"]
    action_blocks = [e for e in elements if e.get("tag") == "action"]
    assert action_blocks, "卡片缺少 action 块（审批按钮）"

    buttons = action_blocks[0]["actions"]
    assert len(buttons) == 2, "应有批准/拒绝两个按钮"

    values = [b["value"] for b in buttons]
    decisions = {v.get("decision") for v in values}
    assert decisions == {"approve", "reject"}
    assert all(v.get("incident_id") == "inc_123" for v in values)


# ══════════════════ 告警去重（WSL 挂载）══════════════════
def test_disk_alert_dedup_by_device() -> None:
    """磁盘告警必须按 device 去重，而不是 mountpoint。

    WSL/Docker Desktop 下同一个物理盘会挂成多个路径
    （/mnt/host/d、/parent-distro/mnt/host/d、/run/desktop/mnt/host/d），
    按 mountpoint 分组会产生 3 条重复告警。按 device(D:) 分组只出 1 条。
    """
    import yaml

    from pathlib import Path as _P

    root = _P(__file__).resolve().parents[2]
    alerts = yaml.safe_load((root / "deploy/prometheus/alerts.yml").read_text(encoding="utf-8"))

    disk_rule = None
    for grp in alerts["groups"]:
        for rule in grp["rules"]:
            if rule.get("alert") == "HostDiskCritical":
                disk_rule = rule
    assert disk_rule is not None, "找不到 HostDiskCritical 规则"

    expr = disk_rule["expr"]
    assert "by (instance, device)" in expr, f"应按 device 去重，实际: {expr}"
    assert "max by (instance, device)" in expr


def test_disk_alert_excludes_nan() -> None:
    """必须过滤 avail=0 的挂载（WSL 的 /run/jfs 会算出 NaN%）。"""
    import yaml

    from pathlib import Path as _P

    root = _P(__file__).resolve().parents[2]
    alerts = yaml.safe_load((root / "deploy/prometheus/alerts.yml").read_text(encoding="utf-8"))
    for grp in alerts["groups"]:
        for rule in grp["rules"]:
            if rule.get("alert") == "HostDiskCritical":
                expr = rule["expr"]
                assert "> 0" in expr, f"缺少 avail>0 过滤（NaN 保护）: {expr}"
                return
    pytest.fail("找不到 HostDiskCritical")
