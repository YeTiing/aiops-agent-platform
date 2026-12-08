"""LangGraph 节点实现（文档 6.2）。

节点流转：
  router_node
    ├─ qa  → qa_node
    └─ diagnose → diagnose_agent_node → plan_and_classify_node
                      ├─ 无需变更 → report_node
                      ├─ L1 通过 Pre-Check → auto_remediate_node → verify_and_rollback_node → report_node
                      └─ L2 / L1 降级 → human_approval_node（interrupt）
                                          ├─ 批准 → execute_and_verify_node → verify_and_rollback_node
                                          └─ 拒绝 → report_node

所有节点都是 async，状态增量返回；副作用（审计、工单）通过 services 层落库。
LLM 不可用时 diagnosis/plan 走规则模式，保证 dev/test 与降级场景仍能出报告。
"""

from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime
from typing import Any

from langgraph.types import interrupt

from app.agent import prompts
from app.agent.llm import LLMError, chat, chat_json, llm_available, parse_json_loose
from app.agent.policy import decide, snapshot_tool_for, target_key_for
from app.agent.state import IncidentState
from app.config import settings
from app.mcp_servers.registry import REGISTRY, invoke_tool
from app.redis_client import release_remediate_cooldown, try_acquire_remediate_cooldown
from app.services.audit import record_action, record_audit, set_incident_fields

log = logging.getLogger(__name__)


# ══════════════════════════ 工具 ══════════════════════════
def _evidence_digest(evidences: list[dict[str, Any]], limit: int = 12) -> str:
    if not evidences:
        return "（暂无证据）"
    lines = []
    for i, e in enumerate(evidences[:limit], start=1):
        lines.append(f"[E{i}] {e.get('source', '?')}: {e.get('summary', '')}")
    if len(evidences) > limit:
        lines.append(f"...（另有 {len(evidences) - limit} 条）")
    return "\n".join(lines)


def _alert_context(payload: dict[str, Any]) -> str:
    if not payload:
        return "（无告警上下文，来自人工提问）"
    alerts = payload.get("alerts") or []
    if not alerts:
        return json.dumps(payload, ensure_ascii=False)[:1200]
    lines = []
    for a in alerts[:5]:
        labels = a.get("labels") or {}
        ann = a.get("annotations") or {}
        lines.append(
            f"- {labels.get('alertname', '?')} "
            f"severity={labels.get('severity', '?')} "
            f"layer={labels.get('layer', '?')} "
            f"labels={json.dumps({k: v for k, v in labels.items() if k not in ('alertname', 'severity', 'layer')}, ensure_ascii=False)}"
            f"\n  说明: {ann.get('summary', '')} {ann.get('description', '')[:200]}"
        )
    return "\n".join(lines)


# ══════════════════════════ 规则模式（LLM 降级） ══════════════════════════
def _rule_route(query: str, payload: dict[str, Any]) -> str:
    """规则模式意图路由。

    判据优先级（避免"502 和 504 有什么区别"被误判为 diagnose）：
    1. 有真实告警 → diagnose
    2. 明确的"现场对象"词（当前/这个渠道/我们线上）或动作词（排查/定位/为什么挂了）→ diagnose
    3. 概念/对比/写法问题（区别/是什么/怎么写/原理/作用）→ qa
    4. 只剩报错码 → qa（问的是含义，不是现场）
    """
    if payload.get("alerts"):
        return "diagnose"

    q = query.strip()
    if not q:
        return "qa"

    # 概念型问法优先判定：这类问题不需要实时取证
    concept_markers = (
        "区别", "是什么", "什么是", "怎么理解", "原理", "作用", "含义", "意思",
        "怎么写", "如何配置", "怎么配置", "教程", "文档", "解释一下",
    )
    if any(m in q for m in concept_markers):
        return "qa"

    # 现场型问法：明确指向当前环境或要求排查
    incident_markers = (
        "排查", "定位", "为什么挂", "为什么报", "挂了", "故障", "告警", "报警",
        "现在", "当前", "刚刚", "刚才", "线上", "我们", "这个渠道", "这台机器",
        "帮我查", "看一下", "分析下", "分析一下",
    )
    if any(m in q for m in incident_markers):
        return "diagnose"

    return "qa"


def _rule_diagnosis(payload: dict[str, Any], evidences: list[dict[str, Any]]) -> dict[str, Any]:
    """规则模式根因推断：按告警名/标签给出保守结论，但必须能对上证据。"""
    alerts = payload.get("alerts") or []
    names = {(a.get("labels") or {}).get("alertname", "") for a in alerts}
    ev_sources = {e.get("source") for e in evidences}

    if "NewAPIChannelAutoDisabled" in names:
        return {
            "root_cause": "渠道被 New API 自动禁用，需确认上游是否已恢复 [E1]",
            "confidence": 0.6,
            "missing": [],
        }
    if "NewAPIStreamTimeoutSpike" in names:
        return {
            "root_cause": "流式响应异常率升高，疑似上游流式中断或网关超时 [E1]",
            "confidence": 0.55,
            "missing": [],
        }
    if "NewAPIGatewayDown" in names:
        return {
            "root_cause": "网关探活失败，服务不可达 [E1]",
            "confidence": 0.7,
            "missing": [],
        }
    if "HostDiskCritical" in names:
        return {
            "root_cause": "磁盘使用率超过阈值，可能影响日志写入与容器运行 [E1]",
            "confidence": 0.7,
            "missing": [],
        }
    if evidences:
        return {
            "root_cause": f"已收集 {len(evidences)} 条证据，未能收敛到单一根因 [E1]",
            "confidence": 0.35,
            "missing": ["需要更精确的指标或日志"],
            "sources": sorted(s for s in ev_sources if s),
        }
    return {
        "root_cause": "证据不足，无法定位根因",
        "confidence": 0.0,
        "missing": ["指标查询失败或未执行"],
    }


def _rule_plan(
    root_cause: str, payload: dict[str, Any], evidences: list[dict[str, Any]]
) -> dict[str, Any]:
    alerts = payload.get("alerts") or []
    names = {(a.get("labels") or {}).get("alertname", "") for a in alerts}
    labels: dict[str, str] = {}
    for a in alerts:
        labels.update(a.get("labels") or {})

    channel_id = labels.get("channel_id")
    model = labels.get("model")

    if "NewAPIChannelAutoDisabled" in names and channel_id:
        return {
            "need_change": True,
            "action": {
                "tool": "newapi_disable_channel",
                "args": {
                    "channel_id": int(channel_id),
                    "reason": f"规则模式：{root_cause}",
                    **({"model_name": model} if model else {}),
                },
                "impact": f"渠道 {channel_id} 停止承接流量，同模型其余渠道分担",
                "expected_outcome": "该渠道不再产生错误请求，整体成功率回升",
            },
            "rollback_hint": "复检失败则把渠道恢复 status=1",
        }
    if "HostDiskCritical" in names:
        mount = labels.get("mountpoint", "/var/log")
        return {
            "need_change": True,
            "action": {
                "tool": "purge_archive_logs",
                "args": {"path": mount, "older_than_days": 30, "max_files": 50},
                "impact": f"{mount} 下 30 天前的归档日志被移入隔离区",
                "expected_outcome": "磁盘使用率下降",
            },
            "rollback_hint": "从 .aiops_quarantine 目录搬回",
        }
    return {
        "need_change": False,
        "reason_if_no_change": "当前证据不足以支撑安全的自动变更，仅输出排障报告",
        "action": None,
    }


# ══════════════════════════ 1. 路由 ══════════════════════════
async def router_node(state: IncidentState) -> dict[str, Any]:
    incident_id = state["incident_id"]
    payload = state.get("alert_payload") or {}
    query = state.get("query") or ""

    if not llm_available():
        intent = _rule_route(query, payload)
        await set_incident_fields(incident_id, intent=intent)
        return {"intent": intent}

    try:
        resp = await chat(
            [
                {"role": "system", "content": prompts.ROUTER_PROMPT},
                {"role": "user", "content": f"告警上下文：\n{_alert_context(payload)}\n\n输入：{query}"},
            ],
            temperature=0.0,
        )
        text = (resp.content or "").strip().lower()
        intent = "diagnose" if "diagnose" in text else "qa"
        if "qa" in text and "diagnose" not in text:
            intent = "qa"
    except LLMError as exc:
        log.warning("router llm failed, fallback to rules: %s", exc)
        intent = _rule_route(query, payload)

    await set_incident_fields(incident_id, intent=intent)
    return {"intent": intent}


# ══════════════════════════ 2. 诊断取证 ══════════════════════════
async def diagnose_agent_node(state: IncidentState) -> dict[str, Any]:
    incident_id = state["incident_id"]
    payload = state.get("alert_payload") or {}
    evidences: list[dict[str, Any]] = list(state.get("evidences") or [])
    used = int(state.get("tool_calls_used") or 0)

    # ── 规则模式：按告警层标签自动取证 ──
    if not llm_available():
        collected, used = await _rule_collect(payload, evidences, used, incident_id)
        diag = _rule_diagnosis(payload, collected)
        return {
            "evidences": collected,
            "tool_calls_used": used,
            "root_cause": diag["root_cause"],
        }

    # ── LLM 模式：ReAct 工具循环 ──
    tools = REGISTRY.l0_definitions()
    messages: list[dict[str, Any]] = [
        {
            "role": "system",
            "content": prompts.DIAGNOSE_PROMPT.format(
                max_tool_calls=settings.max_tool_calls,
                alert_context=_alert_context(payload),
                evidence_digest=_evidence_digest(evidences),
            ),
        },
        {"role": "user", "content": state.get("query") or "请开始排障取证。"},
    ]

    root_cause = state.get("root_cause") or ""
    hit_cap = False
    llm_failures = 0
    for step in range(settings.recursion_limit):
        if used >= settings.max_tool_calls:
            log.info("incident %s hit tool call cap %d", incident_id, settings.max_tool_calls)
            hit_cap = True
            break
        try:
            resp = await chat(messages, tools=tools, tool_choice="auto")
            llm_failures = 0  # 成功即重置连续失败计数
        except LLMError as exc:
            llm_failures += 1
            log.warning(
                "incident %s: diagnose llm failed (%d/%d): %s",
                incident_id,
                llm_failures,
                settings.llm_max_consecutive_failures,
                exc,
            )
            # 单次超时不等于模型不可用（实测该网关 chat 需 5~15s，偶发更久）。
            # 连续失败达到阈值才降级到规则模式，避免一次抖动把排障降成模板拼接。
            if llm_failures < settings.llm_max_consecutive_failures:
                await asyncio.sleep(1.5 * llm_failures)
                continue
            diag = _rule_diagnosis(payload, evidences)
            return {
                "evidences": evidences,
                "tool_calls_used": used,
                "root_cause": diag["root_cause"],
                "error": str(exc),
            }

        if resp.tool_calls:
            messages.append(
                {
                    "role": "assistant",
                    "content": resp.content or "",
                    "tool_calls": resp.tool_calls,
                }
            )
            # 并发执行本轮所有独立只读工具（文档 6.2 要求支持并发）
            results = await _run_tool_calls(resp.tool_calls, used, incident_id)
            for tc, res in results:
                used += 1
                evidences.append(res.to_evidence())
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc.get("id", f"call_{used}"),
                        "content": json.dumps(
                            {"ok": res.ok, "summary": res.summary, "data": res.data},
                            ensure_ascii=False,
                            default=str,
                        )[:4000],
                    }
                )
            continue

        # 无工具调用：尝试解析结论
        try:
            obj = parse_json_loose(resp.content)
            root_cause = str(obj.get("root_cause") or resp.content or "").strip()
            break
        except LLMError:
            root_cause = (resp.content or "").strip()
            break

    # 撞到工具上限时，模型还没给出结论 —— 必须强制收敛，
    # 否则 root_cause 为空会让下游 plan 生成空计划、图走不到 report，
    # 工单永远停在 running（无报告、MTTR 算不出）。
    if hit_cap and not root_cause:
        log.warning("incident %s: tool cap reached without conclusion, forcing wrap-up", incident_id)
        messages.append(
            {
                "role": "user",
                "content": (
                    "工具调用已达上限，不能再调用任何工具。"
                    "请仅基于上面已返回的证据，立即输出 JSON："
                    '{"root_cause": "...", "confidence": 0.0, "missing": ["..."]}'
                    "如果证据不足，root_cause 必须明确写'证据不足以定位到单一根因'并说明缺什么。"
                ),
            }
        )
        try:
            # 收口调用必须快：此时已经用满工具预算，不能让一次 60s×3 的重试
            # 把工单拖到 3 分钟以上（实测出现过 94s）。降重试、缩超时。
            resp = await chat(
                messages, json_mode=True, max_retries=1, timeout_cap=20.0
            )
            obj = parse_json_loose(resp.content)
            root_cause = str(obj.get("root_cause") or "").strip()
        except LLMError as exc:
            log.warning("incident %s: wrap-up llm failed: %s", incident_id, exc)

        if not root_cause:
            diag = _rule_diagnosis(payload, evidences)
            root_cause = (
                f"已达工具调用上限（{settings.max_tool_calls} 次），"
                f"未能收敛到单一根因。{diag['root_cause']}"
            )

    if not root_cause:
        root_cause = _rule_diagnosis(payload, evidences)["root_cause"]

    return {"evidences": evidences, "tool_calls_used": used, "root_cause": root_cause}


async def _run_tool_calls(
    tool_calls: list[dict[str, Any]], used: int, incident_id: str
) -> list[tuple[dict[str, Any], Any]]:
    """并发执行只读工具；并发不安全的一律串行。

    step_no 用全局计数器 + 单轮内偏移，保证同轮并发调用不会撞同一个
    step_no（此前全部传 used+1，审计里同轮工具无法按顺序区分）。
    """
    parsed: list[tuple[dict[str, Any], str, dict[str, Any]]] = []
    for tc in tool_calls:
        fn = tc.get("function") or {}
        name = fn.get("name") or ""
        try:
            args = json.loads(fn.get("arguments") or "{}")
        except json.JSONDecodeError:
            args = {}
        parsed.append((tc, name, args))

    async def run_one(
        tc: dict[str, Any], name: str, args: dict[str, Any], slot: int
    ):
        spec = REGISTRY.get(name)
        if spec is None:
            from app.mcp_servers.registry import ToolResult

            return tc, ToolResult(
                tool_name=name,
                risk_level="L0",
                ok=False,
                data=None,
                summary=f"未知工具 {name}",
                duration_ms=0,
                error="tool_not_found",
            )
        res = await invoke_tool(name, args)
        await record_audit(incident_id, used + slot + 1, res)
        return tc, res

    # 保持声明顺序，逐个分配稳定 slot
    indexed = [(i, tc, n, a) for i, (tc, n, a) in enumerate(parsed)]
    safe = [
        (i, tc, n, a)
        for i, tc, n, a in indexed
        if (REGISTRY.get(n) and REGISTRY.get(n).concurrency_safe)
    ]
    unsafe = [
        (i, tc, n, a)
        for i, tc, n, a in indexed
        if not (REGISTRY.get(n) and REGISTRY.get(n).concurrency_safe)
    ]

    out: list[tuple[dict[str, Any], Any]] = []
    if safe:
        out.extend(
            await asyncio.gather(*(run_one(tc, n, a, i) for i, tc, n, a in safe))
        )
    for i, tc, n, a in unsafe:  # noqa: B007
        out.append(await run_one(tc, n, a, i))
    return out


async def _rule_collect(
    payload: dict[str, Any],
    evidences: list[dict[str, Any]],
    used: int,
    incident_id: str,
) -> tuple[list[dict[str, Any]], int]:
    """规则模式取证：按告警的 layer/channel 标签决定查什么。"""
    alerts = payload.get("alerts") or []
    labels: dict[str, str] = {}
    names: set[str] = set()
    for a in alerts:
        labels.update(a.get("labels") or {})
        names.add((a.get("labels") or {}).get("alertname", ""))

    layer = labels.get("layer", "")
    channel_id = labels.get("channel_id")
    model = labels.get("model")
    collected = list(evidences)

    async def call(name: str, args: dict[str, Any]) -> None:
        nonlocal used
        if used >= settings.max_tool_calls:
            return
        res = await invoke_tool(name, args)
        used += 1
        await record_audit(incident_id, used, res)
        collected.append(res.to_evidence())

    if layer in ("business", "") or "NewAPI" in "".join(names):
        if channel_id:
            await call("query_prometheus", {"promql": f'newapi_channel_status_5m_max{{channel_id="{channel_id}"}}'})
            await call("newapi_query_channel_errors", {"channel_id": int(channel_id), "minutes": 10})
            if model:
                await call("newapi_list_healthy_backups", {"model_name": model, "exclude_channel_id": int(channel_id)})
        else:
            await call("query_prometheus", {"promql": "newapi_channel_status_5m_max"})
            await call("query_prometheus", {"promql": "newapi_stream_abnormal_rate"})

    if layer == "gateway" or any("Gateway" in n for n in names):
        await call("query_prometheus", {"promql": "sum by (status) (rate(nginx_http_requests_total[5m]))"})
        url = labels.get("instance") or settings.prometheus_url
        await call("probe_network", {"url": url if str(url).startswith("http") else f"http://{url}"})

    if layer == "network":
        inst = labels.get("instance", "")
        if inst.startswith("http"):
            await call("probe_network", {"url": inst})

    if layer == "infra" or any(n in ("HostDiskCritical", "HostMemoryCritical") for n in names):
        await call("inspect_host_resources", {})
        await call("query_prometheus", {"promql": "node_filesystem_avail_bytes"})

    if not collected:
        await call("query_prometheus", {"promql": "up"})

    # RAG 兜底：用告警名检索 SOP
    if names:
        await call("search_ops_runbook", {"query": " ".join(sorted(names)), "top_k": 3})

    return collected, used


# ══════════════════════════ 3. 计划 + 分级 ══════════════════════════
async def plan_and_classify_node(state: IncidentState) -> dict[str, Any]:
    incident_id = state["incident_id"]
    payload = state.get("alert_payload") or {}
    evidences = state.get("evidences") or []
    root_cause = state.get("root_cause") or ""

    # ── 生成计划 ──
    plan: dict[str, Any]
    if llm_available():
        actions_desc = "\n".join(
            f"- {t.name}({json.dumps(t.parameters.get('properties', {}), ensure_ascii=False)[:120]}) "
            f"[{t.risk_level}] {t.description}"
            for t in REGISTRY.all()
            if t.risk_level in ("L1", "L2")
        )
        try:
            plan, _ = await chat_json(
                [
                    {"role": "system", "content": prompts.PLAN_PROMPT.format(
                        root_cause=root_cause,
                        evidence_digest=_evidence_digest(evidences),
                        available_actions=actions_desc,
                    )},
                    {"role": "user", "content": "请给出处置方案 JSON。"},
                ]
            )
        except LLMError as exc:
            log.warning("plan llm failed, fallback: %s", exc)
            plan = _rule_plan(root_cause, payload, evidences)
    else:
        plan = _rule_plan(root_cause, payload, evidences)

    # ── 分级（硬编码 Policy Engine，不采信模型） ──
    policy = None
    risk_level = "L0"
    if plan.get("need_change") and plan.get("action"):
        tool_name = str(plan["action"].get("tool") or "")
        args = plan["action"].get("args") or {}
        policy = await decide(tool_name, args)
        risk_level = policy.effective_risk
        plan["action"]["risk_level"] = risk_level
        plan["action"]["policy"] = policy.as_dict()

        # 快照（变更前必须落，供回滚）
        snap_tool = snapshot_tool_for(tool_name)
        if snap_tool:
            snap_res = await invoke_tool(snap_tool, {"channel_id": args.get("channel_id", 0)})
            await record_audit(incident_id, 99, snap_res)
            if snap_res.ok:
                plan["action"]["snapshot"] = {
                    "mode": "state",
                    "payload": (snap_res.data or {}).get("snapshot", {}),
                }
                evidences = evidences + [snap_res.to_evidence()]
    else:
        risk_level = "L0"

    await set_incident_fields(
        incident_id,
        risk_level=risk_level,
        remediation_plan=plan,
        root_cause=root_cause,
    )

    return {
        "remediation_plan": plan,
        "evidences": evidences,
        "approval_status": "pending" if policy and policy.requires_approval else "auto",
    }


# ══════════════════════════ 4. L2 人工审批（interrupt） ══════════════════════════
async def human_approval_node(state: IncidentState) -> dict[str, Any]:
    """文档 6.2：调用 interrupt() 暂停并持久化，等待 /api/v1/approvals/{id} 回调恢复。

    thread_id 必须等于 incident_id（ANALYSIS B2），否则另一进程无法 resume。
    """
    incident_id = state["incident_id"]
    plan = state.get("remediation_plan") or {}
    action = plan.get("action") or {}

    await set_incident_fields(
        incident_id,
        status="pending_approval",
        remediation_plan=plan,
    )

    approval_payload = {
        "incident_id": incident_id,
        "root_cause": state.get("root_cause"),
        "risk_level": "L2",
        "action": {
            "tool": action.get("tool"),
            "args": action.get("args"),
            "impact": action.get("impact"),
            "expected_outcome": action.get("expected_outcome"),
        },
        "evidence_digest": _evidence_digest(state.get("evidences") or []),
        "timeout_minutes": settings.approval_timeout_minutes,
    }

    # 推送审批卡片（飞书/企微）。失败不阻断流程 —— 控制台审批页始终可用。
    try:
        from app.services.notifier import notify_approval_needed

        await notify_approval_needed(approval_payload)
    except Exception as exc:  # noqa: BLE001
        log.warning("审批通知发送失败（不影响控制台审批）: %s", exc)

    _gauge_pending_approval(+1)

    # 阻塞点：图状态被 checkpointer 持久化，进程重启也能恢复
    decision = interrupt(approval_payload)
    status = "approved" if (decision or {}).get("decision") == "approve" else "rejected"
    await set_incident_fields(incident_id, status=status)
    _gauge_pending_approval(-1)
    return {
        "approval_status": status,
        "approval_decision": decision or {"decision": "reject", "reason": "no decision"},
    }


def _gauge_pending_approval(delta: int) -> None:
    """维护待审批队列长度指标（Grafana 与 AIOpsIncidentBacklog 告警依赖）。"""
    try:
        from app.api.metrics import INCIDENTS_PENDING_APPROVAL

        INCIDENTS_PENDING_APPROVAL.inc(delta)
        if INCIDENTS_PENDING_APPROVAL._value.get() < 0:  # type: ignore[attr-defined]
            INCIDENTS_PENDING_APPROVAL.set(0)
    except Exception:  # noqa: BLE001
        pass


def _observe_incident(severity: str, status: str, duration_sec: float | None) -> None:
    """埋点：工单耗时直方图（MTTR 看板依赖）。"""
    try:
        from app.api.metrics import INCIDENT_DURATION

        if duration_sec is not None and duration_sec >= 0:
            INCIDENT_DURATION.observe(duration_sec)
    except Exception:  # noqa: BLE001
        pass


# ══════════════════════════ 5a. L1 自动执行 ══════════════════════════
async def auto_remediate_node(state: IncidentState) -> dict[str, Any]:
    return await _execute_plan(state, approved_by=None)


# ══════════════════════════ 5b. L2 审批后执行 ══════════════════════════
async def execute_and_verify_node(state: IncidentState) -> dict[str, Any]:
    decision = state.get("approval_decision") or {}
    approver = decision.get("approver") or "unknown"
    return await _execute_plan(state, approved_by=approver)


async def _execute_plan(state: IncidentState, approved_by: str | None) -> dict[str, Any]:
    incident_id = state["incident_id"]
    plan = state.get("remediation_plan") or {}
    action = plan.get("action") or {}

    if not plan.get("need_change") or not action.get("tool"):
        return {"snapshot": None}

    tool_name = str(action["tool"])
    args = dict(action.get("args") or {})
    snapshot = action.get("snapshot") or state.get("snapshot")
    risk = action.get("risk_level") or "L2"
    target_key = target_key_for(tool_name, args)

    # L1 冷却锁：同一对象 30 分钟内只自动处置一次（防震荡死循环）
    if risk == "L1":
        if not await try_acquire_remediate_cooldown(target_key):
            log.warning("incident %s: cooldown lock held for %s, skip", incident_id, target_key)
            await set_incident_fields(incident_id, status="failed")
            return {
                "snapshot": snapshot,
                "verify_result": {
                    "executed": False,
                    "reason": f"{target_key} 处于 30 分钟冷却期，本次不重复执行",
                },
            }

    await set_incident_id_status(incident_id, "executing")
    await set_incident_fields(incident_id, status="executing")

    res = await invoke_tool(tool_name, args)
    await record_audit(incident_id, 100, res)

    # destructive 动作的真实回滚点要在**执行后**才知道：
    # purge_archive_logs 的 quarantine_dir、purge_cache_keys 的 dump 存档
    # 都是工具返回值，不在执行前快照里。不回写的话人工回滚拿不到这些信息，
    # 等于回滚不可用（表现为"隔离区不存在，无法搬回"）。
    if res.ok and isinstance(res.data, dict):
        extra = {
            k: res.data[k]
            for k in ("quarantine_dir", "dump", "count", "mode")
            if k in res.data
        }
        if extra:
            merged = dict(snapshot or {})
            payload = merged.get("payload")
            if isinstance(payload, dict):
                merged["payload"] = {**payload, **extra}
            else:
                merged = {"mode": "snapshot", "payload": {**merged, **extra}}
            snapshot = merged

    action_row = await record_action(
        incident_id=incident_id,
        action_type=action.get("tool", "unknown"),
        risk_level=risk,
        before_snapshot=snapshot or {},
        approval_status="approved" if approved_by else "auto",
        approver=approved_by,
    )

    if not res.ok:
        await set_incident_fields(incident_id, status="failed")
        return {
            "snapshot": snapshot,
            "verify_result": {
                "executed": False,
                "error": res.error,
                "action_id": action_row,
            },
        }

    return {
        "snapshot": snapshot,
        "verify_result": {"executed": True, "action_id": action_row, "result": res.data},
    }


async def set_incident_id_status(incident_id: str, status: str) -> None:
    await set_incident_fields(incident_id, status=status)


# ══════════════════════════ 6. 复检 + 自动回滚 ══════════════════════════
async def verify_and_rollback_node(state: IncidentState) -> dict[str, Any]:
    from app.agent.verifier import verify_and_maybe_rollback

    incident_id = state["incident_id"]
    verify = state.get("verify_result") or {}

    if not verify.get("executed"):
        return {}

    plan = state.get("remediation_plan") or {}
    action = plan.get("action") or {}

    result = await verify_and_maybe_rollback(
        incident_id=incident_id,
        tool_name=str(action.get("tool") or ""),
        args=dict(action.get("args") or {}),
        snapshot=state.get("snapshot") or action.get("snapshot"),
        action_id=verify.get("action_id"),
        payload=state.get("alert_payload") or {},
    )
    return {"verify_result": {**verify, **result}}


# ══════════════════════════ 7. 纯问答 ══════════════════════════
async def qa_node(state: IncidentState) -> dict[str, Any]:
    incident_id = state["incident_id"]
    query = state.get("query") or ""

    res = await invoke_tool("search_ops_runbook", {"query": query, "top_k": settings.rag_top_k})
    await record_audit(incident_id, 1, res)
    hits = (res.data or {}).get("hits") or []
    rejected = bool((res.data or {}).get("rejected"))

    if not hits or rejected:
        report = (
            "知识库中没有足够相关的文档。\n\n"
            f"检索查询：{query}\n"
            f"最高相关性：{hits[0]['score'] if hits else 0:.3f}（阈值 {settings.rag_reject_score}）\n\n"
            "建议补充该报错码对应的 SOP 文档后重试。"
        )
        # 拒答也是"处理完成"：必须落 resolved，否则工单永远停在 running
        await set_incident_fields(
            incident_id,
            root_cause=report,
            report_md=report,
            status="resolved",
            resolved_at=datetime.now(UTC),
        )
        return {
            "evidences": [res.to_evidence()],
            "final_report": report,
        }

    context = "\n\n".join(
        f"[{i}] 来源: {h['citation']}\n{h['content'][:1200]}"
        for i, h in enumerate(hits, start=1)
    )

    if llm_available():
        try:
            resp = await chat(
                [
                    {"role": "system", "content": prompts.QA_PROMPT.format(context=context, question=query)},
                    {"role": "user", "content": query},
                ]
            )
            answer = resp.content
        except LLMError as exc:
            log.warning("qa llm failed: %s", exc)
            answer = _qa_extractive(query, hits)
    else:
        answer = _qa_extractive(query, hits)

    await set_incident_fields(
        incident_id,
        report_md=answer,
        status="resolved",
        resolved_at=datetime.now(UTC),
    )
    return {"evidences": [res.to_evidence()], "final_report": answer}


def _qa_extractive(query: str, hits: list[dict[str, Any]]) -> str:
    parts = [f"**问题**：{query}\n", "**检索到的 SOP 片段**：\n"]
    for i, h in enumerate(hits[:3], start=1):
        parts.append(
            f"### [{i}] {h['citation']}\n{h['content'][:900]}\n"
        )
    parts.append("\n（当前为规则模式输出：仅摘录知识库原文，未做语言润色）")
    return "\n".join(parts)


# ══════════════════════════ 8. 报告 ══════════════════════════
async def report_node(state: IncidentState) -> dict[str, Any]:
    incident_id = state["incident_id"]
    evidences = state.get("evidences") or []
    root_cause = state.get("root_cause") or ""
    plan = state.get("remediation_plan") or {}
    verify = state.get("verify_result") or {}
    approval = state.get("approval_status") or "auto"

    action = plan.get("action") or {}
    action_summary = (
        f"{action.get('tool')}({json.dumps(action.get('args', {}), ensure_ascii=False)}) "
        f"风险={action.get('risk_level', '-')} 影响={action.get('impact', '-')}"
        if plan.get("need_change")
        else (plan.get("reason_if_no_change") or "无需变更")
    )
    verify_summary = (
        f"executed={verify.get('executed')} passed={verify.get('passed')} "
        f"rolled_back={verify.get('rolled_back')} detail={verify.get('detail', verify.get('reason', '-'))}"
        if verify
        else "未执行变更"
    )

    if llm_available():
        try:
            resp = await chat(
                [
                    {
                        "role": "system",
                        "content": prompts.REPORT_PROMPT.format(
                            root_cause=root_cause,
                            evidence_digest=_evidence_digest(evidences, limit=20),
                            action_summary=action_summary,
                            verify_summary=verify_summary,
                            approval_summary=approval,
                        ),
                    },
                    {"role": "user", "content": "生成报告。"},
                ]
            )
            report = resp.content
        except LLMError as exc:
            log.warning("report llm failed: %s", exc)
            report = _rule_report(root_cause, evidences, action_summary, verify_summary, approval)
    else:
        report = _rule_report(root_cause, evidences, action_summary, verify_summary, approval)

    final_status = "resolved"
    if verify.get("rolled_back"):
        final_status = "rolled_back"
    elif verify and verify.get("executed") and verify.get("passed") is False:
        # 复检失败且回滚也失败：不能标 rolled_back（那会骗人），
        # 标 failed 提醒必须人工介入。
        final_status = "failed"
    elif approval == "rejected":
        final_status = "rejected"

    await set_incident_fields(
        incident_id, report_md=report, status=final_status, resolved_at=datetime.now(UTC)
    )

    # MTTR 埋点：报告节点是工单闭环的终点
    try:
        from sqlalchemy import select

        from app.db import session_scope
        from app.models.orm import Incident

        async with session_scope() as session:
            inc = await session.get(Incident, incident_id)
            if inc is not None and inc.created_at is not None:
                created = (
                    inc.created_at
                    if inc.created_at.tzinfo
                    else inc.created_at.replace(tzinfo=UTC)
                )
                _observe_incident(
                    inc.severity,
                    final_status,
                    (datetime.now(UTC) - created).total_seconds(),
                )
    except Exception:  # noqa: BLE001
        pass

    # 结论通知（飞书/企微）。失败不阻断。
    try:
        from app.services.notifier import notify_summary

        await notify_summary(
            incident_id=incident_id,
            title=state.get("query") or "",
            severity="critical",
            root_cause=root_cause,
            report=report,
            status=final_status,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("结论通知发送失败: %s", exc)

    return {"final_report": report}


def _rule_report(
    root_cause: str,
    evidences: list[dict[str, Any]],
    action_summary: str,
    verify_summary: str,
    approval: str,
) -> str:
    lines = ["### 结论", root_cause or "证据不足，未能定位到单一根因", "", "### 证据链"]
    if evidences:
        for i, e in enumerate(evidences, start=1):
            lines.append(f"- [E{i}] {e.get('source')}: {e.get('summary')}")
    else:
        lines.append("- （无）")
    lines += [
        "",
        "### 处置过程",
        f"- 审批状态：{approval}",
        f"- 动作：{action_summary}",
        "",
        "### 复检结果",
        f"- {verify_summary}",
        "",
        "### 后续建议",
        "- 若同类告警反复出现，请补充对应 SOP 到知识库并检查上游稳定性。",
    ]
    return "\n".join(lines)
