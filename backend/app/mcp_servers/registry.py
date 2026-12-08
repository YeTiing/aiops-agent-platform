"""工具注册表 + 风险等级映射（硬编码，不由模型决定）。

分层：
- L0 只读：永远允许，单工具超时 10s
- L1 低危可逆：需 policy Pre-Check 通过 + 冷却锁
- L2 高危：需人工审批

注册表是唯一事实源：policy.py 从它取风险等级，绝不采信模型输出里的 risk_level。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from app.config import settings

log = logging.getLogger(__name__)

RiskLevel = Literal["L0", "L1", "L2"]


class ToolError(Exception):
    """工具执行失败，携带可审计的错误码。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass
class ToolSpec:
    name: str
    description: str
    risk_level: RiskLevel
    func: Callable[..., Awaitable[Any]]
    # 参数 schema（简版 JSON Schema，用于生成 LLM function calling 定义）
    parameters: dict[str, Any] = field(default_factory=dict)
    # 是否可并发执行（只读工具可并发，写操作一律串行）
    concurrency_safe: bool = True
    # 超时秒数，默认取 settings.tool_timeout
    timeout: float | None = None
    # 业务插件归属（base / newapi）
    plugin: str = "base"
    # 动作类型（用于 remediation_actions.action_type 与回滚路由）
    action_type: str | None = None
    # 语义标签：reversible / destructive / diagnostic
    semantics: Literal["reversible", "destructive", "diagnostic"] = "diagnostic"

    def to_openai_tool(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters
                or {"type": "object", "properties": {}, "additionalProperties": False},
            },
        }

    @property
    def effective_timeout(self) -> float:
        return self.timeout if self.timeout is not None else settings.tool_timeout


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> None:
        if spec.name in self._tools:
            log.warning("tool %s already registered, overwriting", spec.name)
        self._tools[spec.name] = spec

    def get(self, name: str) -> ToolSpec | None:
        return self._tools.get(name)

    def require(self, name: str) -> ToolSpec:
        spec = self._tools.get(name)
        if spec is None:
            raise ToolError("tool_not_found", f"未注册的工具: {name}")
        return spec

    def all(self) -> list[ToolSpec]:
        return list(self._tools.values())

    def by_risk(self, level: RiskLevel) -> list[ToolSpec]:
        return [t for t in self._tools.values() if t.risk_level == level]

    def l0_definitions(self) -> list[dict[str, Any]]:
        """喂给 LLM 的只读工具定义。诊断阶段只暴露 L0 —— 模型无法直接触及写操作。"""
        return [t.to_openai_tool() for t in self._tools.values() if t.risk_level == "L0"]

    def risk_of(self, name: str) -> RiskLevel:
        """风险等级只从注册表读，不接受模型自述（ANALYSIS 5.1）。"""
        return self.require(name).risk_level


REGISTRY = ToolRegistry()


def tool(
    name: str,
    description: str,
    risk_level: RiskLevel = "L0",
    *,
    parameters: dict[str, Any] | None = None,
    timeout: float | None = None,
    concurrency_safe: bool = True,
    plugin: str = "base",
    action_type: str | None = None,
    semantics: Literal["reversible", "destructive", "diagnostic"] = "diagnostic",
) -> Callable[[Callable[..., Awaitable[Any]]], Callable[..., Awaitable[Any]]]:
    """装饰器：注册工具。"""

    def deco(fn: Callable[..., Awaitable[Any]]) -> Callable[..., Awaitable[Any]]:
        REGISTRY.register(
            ToolSpec(
                name=name,
                description=description,
                risk_level=risk_level,
                func=fn,
                parameters=parameters or {},
                timeout=timeout,
                concurrency_safe=concurrency_safe,
                plugin=plugin,
                action_type=action_type,
                semantics=semantics,
            )
        )
        return fn

    return deco


@dataclass
class ToolResult:
    tool_name: str
    risk_level: RiskLevel
    ok: bool
    data: Any
    summary: str
    duration_ms: int
    error: str | None = None
    result_hash: str | None = None
    # 调用参数：审计需要能还原"用什么参数调的"，
    # 否则 tool_audit_logs.args_json 永远是空对象，事后无法复盘。
    args: dict[str, Any] = field(default_factory=dict)

    def to_evidence(self) -> dict[str, Any]:
        return {
            "kind": _evidence_kind(self.tool_name),
            "source": self.tool_name,
            "summary": self.summary,
            "detail": {
                "ok": self.ok,
                "hash": self.result_hash,
                "args": _truncate_data(self.args, limit=1000),
                "data": _truncate_data(self.data),
            },
        }


def _evidence_kind(tool_name: str) -> str:
    if "prometheus" in tool_name or "metric" in tool_name:
        return "metric"
    if "log" in tool_name:
        return "log"
    if "probe" in tool_name or "network" in tool_name or "dns" in tool_name:
        return "network"
    if "runbook" in tool_name or "rag" in tool_name or "search" in tool_name:
        return "rag"
    if "snapshot" in tool_name:
        return "snapshot"
    return "note"


def _truncate_data(data: Any, limit: int = 6000) -> Any:
    """证据入库前截断：避免单条证据把 prompt 撑爆（ANALYSIS 5.1 日志截断）。"""
    try:
        raw = json.dumps(data, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        return str(data)[:limit]
    if len(raw) <= limit:
        return data
    return {"_truncated": True, "_preview": raw[:limit], "_original_len": len(raw)}


async def invoke_tool(
    name: str, args: dict[str, Any] | None = None, *, step_no: int = 0
) -> ToolResult:
    """统一调用入口：超时、异常兜底、结果摘要与哈希（供审计）。"""
    args = args or {}
    spec = REGISTRY.get(name)
    if spec is None:
        # 未注册工具返回结构化错误，不抛异常：诊断阶段模型可能瞎编工具名，
        # 抛异常会打断整条 ReAct 循环。
        return ToolResult(
            tool_name=name,
            risk_level="L0",
            ok=False,
            data=None,
            summary=f"未注册的工具: {name}",
            duration_ms=0,
            error=f"tool_not_found: 未注册的工具: {name}",
        )
    started = time.perf_counter()
    try:
        async with asyncio.timeout(spec.effective_timeout):
            data = await spec.func(**(args or {}))
        duration_ms = int((time.perf_counter() - started) * 1000)
        payload = json.dumps(data, ensure_ascii=False, default=str, sort_keys=True)
        _observe_tool(name, spec.risk_level, True, duration_ms)
        return ToolResult(
            tool_name=name,
            risk_level=spec.risk_level,
            ok=True,
            data=data,
            summary=_summarize(name, data),
            duration_ms=duration_ms,
            result_hash=hashlib.sha256(payload.encode()).hexdigest()[:32],
            args=args,
        )
    except TimeoutError:
        duration_ms = int((time.perf_counter() - started) * 1000)
        log.warning("tool %s timeout after %.1fs", name, spec.effective_timeout)
        _observe_tool(name, spec.risk_level, False, duration_ms)
        return ToolResult(
            tool_name=name,
            risk_level=spec.risk_level,
            ok=False,
            data=None,
            summary=f"{name} 超时（>{spec.effective_timeout:.0f}s）",
            duration_ms=duration_ms,
            args=args,
            error=f"timeout after {spec.effective_timeout:.0f}s",
        )
    except ToolError as exc:
        duration_ms = int((time.perf_counter() - started) * 1000)
        _observe_tool(name, spec.risk_level, False, duration_ms)
        return ToolResult(
            tool_name=name,
            risk_level=spec.risk_level,
            ok=False,
            data=None,
            summary=f"{name} 失败: {exc.message}",
            duration_ms=duration_ms,
            args=args,
            error=f"{exc.code}: {exc.message}",
        )
    except Exception as exc:  # noqa: BLE001
        duration_ms = int((time.perf_counter() - started) * 1000)
        log.exception("tool %s raised", name)
        _observe_tool(name, spec.risk_level, False, duration_ms)
        return ToolResult(
            tool_name=name,
            risk_level=spec.risk_level,
            ok=False,
            data=None,
            summary=f"{name} 异常: {type(exc).__name__}",
            duration_ms=duration_ms,
            args=args,
            error=f"{type(exc).__name__}: {exc}",
        )


def _observe_tool(name: str, risk: str, ok: bool, duration_ms: int) -> None:
    """埋点：工具调用次数与耗时。Grafana 的自愈/MTR 看板依赖这些。"""
    try:
        from app.api.metrics import TOOL_CALLS, TOOL_DURATION

        TOOL_CALLS.labels(tool=name, risk=risk, ok=str(ok).lower()).inc()
        TOOL_DURATION.labels(tool=name).observe(duration_ms / 1000.0)
    except Exception:  # noqa: BLE001 - 埋点失败绝不能影响工具本身
        pass


def _summarize(name: str, data: Any) -> str:
    """生成人类可读的一句话摘要，进证据链与审计。"""
    if data is None:
        return f"{name}: 无数据"
    if isinstance(data, dict):
        if "summary" in data and isinstance(data["summary"], str):
            return f"{name}: {data['summary']}"
        keys = list(data.keys())[:6]
        return f"{name}: {', '.join(f'{k}={_short(data[k])}' for k in keys)}"
    if isinstance(data, list):
        return f"{name}: {len(data)} 条"
    return f"{name}: {_short(data)}"


def _short(v: Any, n: int = 40) -> str:
    s = str(v)
    return s if len(s) <= n else s[: n - 1] + "…"


def load_all_tools() -> None:
    """导入即注册。"""
    from app.mcp_servers import base_ops_mcp, newapi_mcp  # noqa: F401
