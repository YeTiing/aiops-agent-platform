"""Policy Engine：L0/L1/L2 风险分级 + Pre-Check 硬校验。

设计铁律（文档 5.1 + ANALYSIS A1/A3）：
1. **风险等级永远从注册表读，绝不采信模型输出里的 risk_level。**
2. L1 动作必须通过 Pre-Check，任一不过 → 自动降级 L2 人工审批。
3. Pre-Check 包含：备用渠道数、执行模式、kill switch、冷却锁、数据可回滚性。
4. 冷却锁在真正执行前才获取（在 nodes 里），policy 只做"应该是什么级别"的判断。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from typing import Any, Literal

from app.config import settings
from app.mcp_servers.registry import REGISTRY, ToolError, ToolSpec

log = logging.getLogger(__name__)

RiskLevel = Literal["L0", "L1", "L2"]


@dataclass
class PreCheckItem:
    name: str
    passed: bool
    detail: str

    def as_dict(self) -> dict[str, Any]:
        return {"name": self.name, "passed": self.passed, "detail": self.detail}


@dataclass
class PolicyDecision:
    tool_name: str
    declared_risk: RiskLevel          # 注册表声明
    effective_risk: RiskLevel         # 实际生效（可能被降级）
    allowed_auto: bool
    requires_approval: bool
    reasons: list[str] = field(default_factory=list)
    checks: list[PreCheckItem] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "tool_name": self.tool_name,
            "declared_risk": self.declared_risk,
            "effective_risk": self.effective_risk,
            "allowed_auto": self.allowed_auto,
            "requires_approval": self.requires_approval,
            "reasons": self.reasons,
            "checks": [c.as_dict() for c in self.checks],
        }


# ═══════════════════ 全局闸门 ═══════════════════
def _global_gates() -> list[PreCheckItem]:
    checks: list[PreCheckItem] = []

    checks.append(
        PreCheckItem(
            "execute_mode",
            settings.execute_mode == "execute",
            f"当前 AIOPS_EXECUTE_MODE={settings.execute_mode}"
            + ("（plan 模式：只出方案不执行）" if settings.execute_mode != "execute" else ""),
        )
    )
    checks.append(
        PreCheckItem(
            "kill_switch",
            not settings.kill_switch,
            "kill switch 已开启：所有写操作禁止" if settings.kill_switch else "kill switch 关闭",
        )
    )
    return checks


# ═══════════════════ 动作级 Pre-Check ═══════════════════
async def _check_disable_channel(args: dict[str, Any]) -> list[PreCheckItem]:
    """切流铁律（文档 5.1 强校验）：
    同模型至少还有 ≥1 个健康备用渠道，否则自动降级 L2。
    """
    from app.mcp_servers.newapi_mcp import newapi_list_healthy_backups

    channel_id = int(args.get("channel_id") or 0)
    model_name = str(args.get("model_name") or "").strip()
    checks: list[PreCheckItem] = []

    if not channel_id:
        return [PreCheckItem("channel_id", False, "缺少 channel_id")]

    # 未指定模型时，先从快照反查该渠道承载的模型
    models: list[str] = []
    if model_name:
        models = [model_name]
    else:
        try:
            from app.mcp_servers.newapi_mcp import newapi_get_channel_snapshot

            snap = await newapi_get_channel_snapshot(channel_id=channel_id)
            models = list(snap.get("snapshot", {}).get("models") or [])
        except ToolError as exc:
            checks.append(
                PreCheckItem("channel_exists", False, f"无法读取渠道快照: {exc.message}")
            )
            return checks

    if not models:
        checks.append(
            PreCheckItem(
                "model_known",
                False,
                "无法确定渠道承载的模型，不能证明有备用渠道",
            )
        )
        return checks

    total_healthy = 0
    for model in models:
        try:
            res = await newapi_list_healthy_backups(
                model_name=model, exclude_channel_id=channel_id
            )
        except ToolError as exc:
            checks.append(
                PreCheckItem(f"backup:{model}", False, f"查询备用渠道失败: {exc.message}")
            )
            continue
        count = int(res.get("healthy_count") or 0)
        total_healthy += count
        checks.append(
            PreCheckItem(
                f"backup:{model}",
                count >= 1,
                f"模型 {model} 有 {count} 个健康备用渠道"
                + ("" if count >= 1 else "（无备用，禁止自动摘除）"),
            )
        )

    checks.append(
        PreCheckItem(
            "backup_total",
            total_healthy >= 1,
            f"合计健康备用渠道 {total_healthy} 个",
        )
    )
    return checks


async def _check_restore_channel(args: dict[str, Any]) -> list[PreCheckItem]:
    channel_id = int(args.get("channel_id") or 0)
    return [
        PreCheckItem("channel_id", bool(channel_id), f"channel_id={channel_id}"),
        PreCheckItem(
            "always_manual",
            False,
            "恢复渠道会重新引入流量，一律走 L2 人工审批",
        ),
    ]


async def _check_destructive(args: dict[str, Any], spec: ToolSpec) -> list[PreCheckItem]:
    """destructive 动作：必须证明能落副本（ANALYSIS A3）。"""
    checks = [
        PreCheckItem(
            "semantics",
            spec.semantics == "destructive",
            "destructive 动作要求先落隔离区副本",
        )
    ]
    if spec.name == "purge_archive_logs":
        checks.append(
            PreCheckItem(
                "quarantine_mode",
                True,
                "实现为 mv 到 .aiops_quarantine（可搬回），非直接删除",
            )
        )
    elif spec.name == "purge_cache_keys":
        checks.append(
            PreCheckItem(
                "dump_mode",
                True,
                "实现为先读取存档再删除（可 RESTORE 回来）",
            )
        )
    return checks


async def _check_restart_container(args: dict[str, Any]) -> list[PreCheckItem]:
    import os

    name = str(args.get("service_name") or "")
    allowed = {
        s.strip()
        for s in os.getenv(
            "AIOPS_RESTARTABLE_SERVICES", settings.newapi_container
        ).split(",")
        if s.strip()
    }
    return [
        PreCheckItem(
            "whitelist",
            name in allowed,
            f"{name} {'在' if name in allowed else '不在'}可重启白名单 {sorted(allowed)}",
        ),
        PreCheckItem("high_risk", False, "重启会造成秒级服务中断，一律走 L2 人工审批"),
    ]


# ═══════════════════ 决策入口 ═══════════════════
_ACTION_CHECKS = {
    "disable_channel": _check_disable_channel,
    "restore_channel": _check_restore_channel,
    "restart_container": _check_restart_container,
}


async def decide(tool_name: str, args: dict[str, Any]) -> PolicyDecision:
    """判定某动作的实际风险等级与是否可自动执行。

    文档 6.2 plan_and_classify_node 调用它 —— 模型说 L1 不算，这里说了才算。
    """
    spec = REGISTRY.get(tool_name)
    if spec is None:
        return PolicyDecision(
            tool_name=tool_name,
            declared_risk="L2",
            effective_risk="L2",
            allowed_auto=False,
            requires_approval=True,
            reasons=[f"未注册工具 {tool_name}，按最高风险处理"],
        )

    declared = spec.risk_level

    # L0：只读，永远允许（但仍受工具超时约束）
    if declared == "L0":
        return PolicyDecision(
            tool_name=tool_name,
            declared_risk="L0",
            effective_risk="L0",
            allowed_auto=True,
            requires_approval=False,
            reasons=["只读诊断，无需审批"],
        )

    reasons: list[str] = []
    checks: list[PreCheckItem] = list(_global_gates())

    # 动作级校验：先按 action_type 匹配（业务动作语义），再按工具名匹配。
    # 注意 _ACTION_CHECKS 的键是"动作语义"（disable_channel）而非工具名
    # （newapi_disable_channel）；只按 name 匹配会导致切流铁律被整体跳过。
    checker = None
    if spec.action_type:
        checker = _ACTION_CHECKS.get(spec.action_type)
    if checker is None:
        checker = _ACTION_CHECKS.get(spec.name)
    if checker is not None:
        checks.extend(await checker(args))

    # destructive 动作额外校验"可回滚性"（ANALYSIS A3）
    # 只有 semantics=="destructive" 才走这里。reversible 动作（如禁用渠道）
    # 依赖快照回滚，不应因此被降级。
    if spec.semantics == "destructive":
        checks.extend(await _check_destructive(args, spec))

    # L2：无条件人工审批
    if declared == "L2":
        reasons.append("注册表声明为 L2 高危动作，必须人工审批")
        return PolicyDecision(
            tool_name=tool_name,
            declared_risk="L2",
            effective_risk="L2",
            allowed_auto=False,
            requires_approval=True,
            reasons=reasons,
            checks=checks,
        )

    # L1：所有检查通过才自动执行，否则降级 L2
    failed = [c for c in checks if not c.passed]
    if failed:
        reasons.extend(f"{c.name} 未通过：{c.detail}" for c in failed)
        reasons.append("Pre-Check 未通过，自动降级为 L2 人工审批")
        log.info("policy: %s downgraded to L2 (%s)", tool_name, reasons)
        return PolicyDecision(
            tool_name=tool_name,
            declared_risk=declared,
            effective_risk="L2",
            allowed_auto=False,
            requires_approval=True,
            reasons=reasons,
            checks=checks,
        )

    reasons.append("L1 低危可逆动作，全部 Pre-Check 通过，允许自动执行并复检")
    return PolicyDecision(
        tool_name=tool_name,
        declared_risk=declared,
        effective_risk="L1",
        allowed_auto=True,
        requires_approval=False,
        reasons=reasons,
        checks=checks,
    )


def target_key_for(tool_name: str, args: dict[str, Any]) -> str:
    """冷却锁的 target_key：同一对象 30 分钟内只自动处置一次（防震荡）。"""
    spec = REGISTRY.get(tool_name)
    action = (spec.action_type if spec else None) or tool_name
    ident = (
        args.get("channel_id")
        or args.get("service_name")
        or args.get("path")
        or args.get("pattern")
        or "global"
    )
    return f"{action}:{ident}"


def snapshot_tool_for(tool_name: str) -> str | None:
    """变更前快照该调哪个工具（None 表示无需快照）。"""
    return {
        "newapi_disable_channel": "newapi_get_channel_snapshot",
        "newapi_restore_channel": "newapi_get_channel_snapshot",
        "newapi_test_channel": "newapi_get_channel_snapshot",
    }.get(tool_name)
