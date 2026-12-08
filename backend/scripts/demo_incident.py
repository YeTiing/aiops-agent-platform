"""本地演示：造一条完整工单，不需要接真实 Prometheus / New API。

用法（在 backend 目录下）：
    python -m scripts.demo_incident                    # 渠道自动禁用 → L1/L2 全流程
    python -m scripts.demo_incident --scenario disk    # 磁盘打满
    python -m scripts.demo_incident --scenario qa      # 纯问答
    python -m scripts.demo_incident --approve          # 遇 L2 自动批准
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

logging.basicConfig(level=logging.INFO, format="%(levelname)s [%(name)s] %(message)s")
log = logging.getLogger("demo")


def build_payload(scenario: str) -> tuple[dict, str]:
    now = datetime.now(UTC).isoformat()
    if scenario == "disk":
        name, layer, severity = "HostDiskCritical", "infra", "critical"
        extra = {"mountpoint": "/"}
        summary = "磁盘 / 使用率 91%"
    elif scenario == "stream":
        name, layer, severity = "NewAPIStreamTimeoutSpike", "business", "critical"
        extra = {"channel_id": "7"}
        summary = "渠道 7 流式异常率 23%"
    else:
        name, layer, severity = "NewAPIChannelAutoDisabled", "business", "critical"
        extra = {"channel_id": "7", "channel_name": "openai-main", "model": "gpt-4o"}
        summary = "渠道 7 (openai-main) 被自动禁用"

    payload = {
        "version": "4",
        "status": "firing",
        "alerts": [
            {
                "status": "firing",
                "labels": {
                    "alertname": name,
                    "severity": severity,
                    "layer": layer,
                    **extra,
                    "fingerprint": f"demo-{scenario}-001",
                },
                "annotations": {"summary": summary, "description": "本地演示数据"},
                "startsAt": now,
            }
        ],
        "groupLabels": {"alertname": name},
        "commonLabels": {"severity": severity},
        "commonAnnotations": {},
    }
    return payload, summary


async def main() -> int:
    parser = argparse.ArgumentParser(description="AIOps 本地演示")
    parser.add_argument("--scenario", default="channel", choices=["channel", "disk", "stream", "qa"])
    parser.add_argument("--approve", action="store_true", help="遇到 L2 时自动批准")
    parser.add_argument("--reject", action="store_true", help="遇到 L2 时自动拒绝")
    parser.add_argument("--reingest", action="store_true", help="强制重建知识库")
    parser.add_argument("--wait", type=int, default=0, help="执行后等待秒数（观察状态）")
    args = parser.parse_args()

    from app.agent.graph import close_checkpointer, get_graph, graph_config, init_checkpointer
    from app.config import settings
    from app.db import dispose_db, init_db, session_scope
    from app.mcp_servers import load_all_tools
    from app.models.orm import Incident

    load_all_tools()
    await init_db()
    await init_checkpointer()

    if args.approve:
        settings.execute_mode = "execute"

    # 演示脚本必须自给自足：每次运行都确保知识库已入库。
    # （曾经踩过：手工删库后直接演示，RAG 命中 0 条，被误判为"检索坏掉"）
    try:
        from sqlalchemy import func, select

        from app.db import session_scope as _scope
        from app.models.orm import RagChunk
        from app.rag.ingest import ingest_directory

        async with _scope() as _s:
            existing = int((await _s.execute(select(func.count(RagChunk.id)))).scalar() or 0)

        if existing == 0 or args.reingest:
            stats = await ingest_directory(settings.knowledge_path, force=args.reingest)
            log.info("知识库已灌入: %s", stats.as_dict())
            if stats.failed:
                log.error(
                    "知识库入库有问题（RAG 会无命中）: %s", (stats.errors or [])[:3]
                )
        else:
            log.info("知识库已就绪（%d 个切片）", existing)
    except Exception as exc:  # noqa: BLE001
        log.warning("知识库初始化跳过: %s", exc)

    incident_id = "demo_" + datetime.now(UTC).strftime("%H%M%S")
    is_qa = args.scenario == "qa"

    if is_qa:
        payload = {"alerts": []}
        title = "502 和 504 有什么区别"
        query = title
    else:
        payload, title = build_payload(args.scenario)
        query = title

    async with session_scope() as session:
        session.add(
            Incident(
                id=incident_id,
                fingerprint=f"demo:{incident_id}",
                source="chat" if is_qa else "alert",
                title=title,
                severity="info" if is_qa else "critical",
                status="running",
                alert_payload=payload,
            )
        )

    print(f"\n{'=' * 62}")
    print(f"工单: {incident_id}")
    print(f"标题: {title}")
    print(f"执行模式: {settings.execute_mode}  LLM: {'on' if settings.llm_api_key else 'off(规则模式)'}")
    print(f"{'=' * 62}\n")

    graph = get_graph()
    cfg = graph_config(incident_id)
    final = await graph.ainvoke(
        {
            "incident_id": incident_id,
            "source": "chat" if is_qa else "alert",
            "alert_payload": payload,
            "query": query,
            "evidences": [],
            "tool_calls_used": 0,
            "approval_status": "auto",
        },
        config=cfg,
    )

    async def show(tag: str) -> None:
        from sqlalchemy import select

        from app.models.orm import RemediationAction

        async with session_scope() as session:
            inc = await session.get(Incident, incident_id)
            if inc is None:
                return
            print(f"\n── {tag} ──")
            print(f"  状态    : {inc.status}")
            print(f"  意图    : {inc.intent}")
            print(f"  风险    : {inc.risk_level}")
            print(f"  根因    : {(inc.root_cause or '')[:200]}")
            plan = inc.remediation_plan or {}
            if plan.get("need_change"):
                act = plan.get("action") or {}
                pol = act.get("policy") or {}
                print(f"  动作    : {act.get('tool')}  生效风险={pol.get('effective_risk')} "
                      f"需审批={pol.get('requires_approval')}")
            # 显式查询，避免 async 下惰性加载关系触发 MissingGreenlet
            actions = (
                await session.execute(
                    select(RemediationAction)
                    .where(RemediationAction.incident_id == incident_id)
                    .order_by(RemediationAction.id)
                )
            ).scalars().all()
            for a in actions:
                print(f"  变更#{a.id}: {a.action_type} / 审批={a.approval_status} "
                      f"/ 复检={a.verify_passed} / 回滚={a.rolled_back}")

    await show("首次执行结果")

    approval_status = final.get("approval_status")
    if approval_status == "pending":
        print("\n>>> 已挂起等待 L2 人工审批")
        from langgraph.types import Command

        if args.approve or args.reject:
            decision = "approve" if args.approve else "reject"
            print(f">>> 自动提交审批决定: {decision}")
            final = await graph.ainvoke(
                Command(resume={"decision": decision, "approver": "demo", "comment": "本地演示"}),
                config=cfg,
            )
            await show(f"审批后（{decision}）")
        else:
            print("    用 --approve 或 --reject 可以在演示中自动处理审批")

    if args.wait:
        print(f"\n>>> 等待 {args.wait}s 观察状态…")
        await asyncio.sleep(args.wait)
        await show("最终状态")

    async with session_scope() as session:
        inc = await session.get(Incident, incident_id)
        if inc and inc.report_md:
            print(f"\n── 报告 ──\n{inc.report_md}\n")
        if inc and inc.remediation_plan:
            print("── 处置计划 JSON ──")
            print(json.dumps(inc.remediation_plan, ensure_ascii=False, indent=2, default=str))

    await close_checkpointer()
    await dispose_db()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
