"""通用运维 MCP 工具（L0 只读 + L1/L2 写操作）。

对应文档 6.3 通用基础 MCP Server：
  query_prometheus / probe_network / fetch_container_logs /
  inspect_host_resources / search_ops_runbook / restart_container(L2)

实现约束（ANALYSIS 三）：
- 日志返回截断 ≤50 行 / ≤8KB
- 所有工具单次超时 10s（registry 层强制）
- 写操作只走白名单 API，不拼接任意 shell（ANALYSIS 5.2 第 3 步）
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import socket
import ssl
import time
from datetime import UTC, datetime
from typing import Any

import httpx

from app.config import settings
from app.mcp_servers.registry import ToolError, tool

log = logging.getLogger(__name__)


# ═══════════════════ L0: Prometheus ═══════════════════
@tool(
    "query_prometheus",
    "执行 PromQL 查询并返回时间序列结果。用于获取指标当前值与趋势。",
    "L0",
    parameters={
        "type": "object",
        "properties": {
            "promql": {"type": "string", "description": "PromQL 表达式"},
            "range_minutes": {
                "type": "integer",
                "description": "回看分钟数；0 表示瞬时查询",
                "default": 0,
            },
            "limit": {"type": "integer", "description": "最多返回多少条序列", "default": 10},
        },
        "required": ["promql"],
    },
)
async def query_prometheus(
    promql: str, range_minutes: int = 0, limit: int = 10
) -> dict[str, Any]:
    base = settings.prometheus_url
    timeout = httpx.Timeout(settings.prometheus_timeout)
    async with httpx.AsyncClient(timeout=timeout) as client:
        if range_minutes and range_minutes > 0:
            end = int(time.time())
            start = end - range_minutes * 60
            resp = await client.get(
                f"{base}/api/v1/query_range",
                params={"query": promql, "start": start, "end": end, "step": "30s"},
            )
        else:
            resp = await client.get(f"{base}/api/v1/query", params={"query": promql})
        if resp.status_code != 200:
            raise ToolError("prometheus_http", f"Prometheus 返回 {resp.status_code}")
        payload = resp.json()

    if payload.get("status") != "success":
        raise ToolError(
            "prometheus_query", str(payload.get("error") or "PromQL 执行失败")
        )

    result = payload["data"]["result"]
    series = []
    for item in result[:limit]:
        metric = item.get("metric", {})
        if "values" in item:
            values = [
                {"t": int(ts), "v": _to_float(v)} for ts, v in item["values"][-30:]
            ]
        else:
            values = [{"t": int(payload["data"].get("result") and time.time()), "v": _to_float(item.get("value", [0, "0"])[1])}]
        series.append(
            {
                "labels": metric,
                "legend": _legend(metric),
                "latest": values[-1]["v"] if values else None,
                "values": values,
            }
        )

    summary = (
        f"{len(result)} 条序列"
        if result
        else "无数据（表达式可能不匹配任何序列）"
    )
    if series:
        first = series[0]
        summary = f"{len(result)} 条序列；{first['legend']} latest={first['latest']}"
    return {"summary": summary, "promql": promql, "count": len(result), "series": series}


def _to_float(v: Any) -> float | None:
    try:
        f = float(v)
        return None if f != f else round(f, 6)  # NaN -> None
    except (TypeError, ValueError):
        return None


def _legend(metric: dict[str, str]) -> str:
    for k in ("channel_name", "channel_id", "instance", "model", "job", "mountpoint", "name"):
        if k in metric:
            return f"{k}={metric[k]}"
    return ",".join(f"{k}={v}" for k, v in list(metric.items())[:2]) or "{}"


# ═══════════════════ L0: 网络探测 ═══════════════════
@tool(
    "probe_network",
    "探测 HTTP 端点的 DNS/TCP/TLS/TTFT/HTTP 状态，分解各阶段耗时。",
    "L0",
    parameters={
        "type": "object",
        "properties": {
            "url": {"type": "string", "description": "完整 URL"},
            "check_tls": {"type": "boolean", "default": True},
            "method": {"type": "string", "default": "GET"},
            "timeout": {"type": "number", "default": 10},
        },
        "required": ["url"],
    },
)
async def probe_network(
    url: str, check_tls: bool = True, method: str = "GET", timeout: float = 10
) -> dict[str, Any]:
    parsed = httpx.URL(url)
    host = parsed.host
    if not host:
        raise ToolError("bad_url", f"无法解析主机: {url}")
    port = parsed.port or (443 if parsed.scheme == "https" else 80)

    result: dict[str, Any] = {
        "url": url,
        "host": host,
        "port": port,
        "dns_ms": None,
        "tcp_ms": None,
        "tls_ms": None,
        "ttfb_ms": None,
        "total_ms": None,
        "http_status": None,
        "cert_days_left": None,
        "error": None,
    }
    started = time.perf_counter()

    # DNS
    t0 = time.perf_counter()
    try:
        infos = await asyncio.get_running_loop().getaddrinfo(
            host, port, type=socket.SOCK_STREAM
        )
        result["dns_ms"] = round((time.perf_counter() - t0) * 1000, 2)
        result["resolved_ip"] = infos[0][4][0] if infos else None
    except socket.gaierror as exc:
        result["dns_ms"] = round((time.perf_counter() - t0) * 1000, 2)
        result["error"] = f"DNS 解析失败: {exc}"
        result["total_ms"] = round((time.perf_counter() - started) * 1000, 2)
        return {"summary": f"DNS 失败 {host}", **result}

    # TCP
    t0 = time.perf_counter()
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=timeout
        )
        result["tcp_ms"] = round((time.perf_counter() - t0) * 1000, 2)
        writer.close()
        try:
            await writer.wait_closed()
        except Exception:  # noqa: BLE001
            pass
    except (TimeoutError, OSError) as exc:
        result["tcp_ms"] = round((time.perf_counter() - t0) * 1000, 2)
        result["error"] = f"TCP {host}:{port} 连接失败: {exc}"
        result["total_ms"] = round((time.perf_counter() - started) * 1000, 2)
        return {"summary": f"TCP 失败 {host}:{port}", **result}

    # TLS 证书
    if check_tls and parsed.scheme == "https":
        t0 = time.perf_counter()
        try:
            ctx = ssl.create_default_context()
            async with asyncio.timeout(timeout):
                _, writer = await asyncio.open_connection(host, port, ssl=ctx)
                sslobj = writer.get_extra_info("ssl_object")
                if sslobj is not None:
                    cert = sslobj.getpeercert()
                    not_after = cert.get("notAfter") if cert else None
                    if not_after:
                        exp = datetime.strptime(not_after, "%b %d %H:%M:%S %Y %Z").replace(
                            tzinfo=UTC
                        )
                        result["cert_days_left"] = round(
                            (exp - datetime.now(UTC)).total_seconds() / 86400, 1
                        )
                    result["tls_version"] = sslobj.version()
                writer.close()
                try:
                    await writer.wait_closed()
                except Exception:  # noqa: BLE001
                    pass
            result["tls_ms"] = round((time.perf_counter() - t0) * 1000, 2)
        except Exception as exc:  # noqa: BLE001
            result["tls_ms"] = round((time.perf_counter() - t0) * 1000, 2)
            result["tls_error"] = f"{type(exc).__name__}: {exc}"

    # HTTP 首字节
    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout), follow_redirects=True, verify=True
        ) as client:
            resp = await client.request(method.upper(), url)
            result["http_status"] = resp.status_code
            result["ttfb_ms"] = round((time.perf_counter() - t0) * 1000, 2)
            body = resp.text[:400]
            result["body_preview"] = body
    except Exception as exc:  # noqa: BLE001
        result["ttfb_ms"] = round((time.perf_counter() - t0) * 1000, 2)
        result["error"] = f"HTTP 请求失败: {type(exc).__name__}: {exc}"

    result["total_ms"] = round((time.perf_counter() - started) * 1000, 2)
    summary = (
        f"{url} → HTTP {result['http_status']} / dns={result['dns_ms']}ms "
        f"tcp={result['tcp_ms']}ms tls={result['tls_ms']}ms ttfb={result['ttfb_ms']}ms"
    )
    if result["error"]:
        summary += f" / 错误: {result['error']}"
    return {"summary": summary, **result}


# ═══════════════════ L0: 容器日志 ═══════════════════
@tool(
    "fetch_container_logs",
    "拉取容器最近日志（默认尾部 50 行，按关键词过滤）。",
    "L0",
    parameters={
        "type": "object",
        "properties": {
            "service_name": {"type": "string", "description": "容器名"},
            "keyword": {"type": "string", "description": "过滤关键词，空表示不过滤"},
            "tail": {"type": "integer", "default": 50},
            "since_minutes": {"type": "integer", "default": 15},
        },
        "required": ["service_name"],
    },
)
async def fetch_container_logs(
    service_name: str, keyword: str = "", tail: int = 50, since_minutes: int = 15
) -> dict[str, Any]:
    tail = max(1, min(tail, settings.log_tail_lines))
    if not shutil.which("docker"):
        raise ToolError("no_docker", "本机无 docker CLI，容器日志不可用")

    since = f"{max(1, since_minutes)}m"
    cmd = ["docker", "logs", "--tail", str(tail * 4), "--since", since, service_name]
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.STDOUT,
    )
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=8)
    except TimeoutError:
        proc.kill()
        raise ToolError("docker_timeout", "docker logs 超时") from None

    if proc.returncode != 0:
        raise ToolError(
            "docker_failed", out.decode("utf-8", "replace")[:400] or "docker logs 失败"
        )

    text = out.decode("utf-8", "replace")
    lines = text.splitlines()
    if keyword:
        kw = keyword.lower()
        lines = [ln for ln in lines if kw in ln.lower()]
    lines = lines[-tail:]

    # 双重截断：行数 + 字节
    joined = "\n".join(lines)
    if len(joined) > settings.log_max_bytes:
        joined = joined[-settings.log_max_bytes :]
        lines = joined.splitlines()

    err_hits = sum(
        1 for ln in lines if any(k in ln.lower() for k in ("error", "fatal", "panic", "timeout"))
    )
    return {
        "summary": f"{service_name}: {len(lines)} 行，其中 {err_hits} 行含错误关键字",
        "service": service_name,
        "keyword": keyword,
        "line_count": len(lines),
        "error_like_lines": err_hits,
        "lines": lines,
        "truncated": len(text.splitlines()) > len(lines),
    }


# ═══════════════════ L0: 主机资源 ═══════════════════
@tool(
    "inspect_host_resources",
    "检查主机 CPU/内存/磁盘/TCP 连接数/句柄使用率。",
    "L0",
    parameters={"type": "object", "properties": {}, "additionalProperties": False},
)
async def inspect_host_resources() -> dict[str, Any]:
    result: dict[str, Any] = {}

    # 磁盘
    du = shutil.disk_usage(os.path.abspath(os.sep))
    result["disk"] = {
        "total_gb": round(du.total / 1024**3, 2),
        "used_gb": round(du.used / 1024**3, 2),
        "free_gb": round(du.free / 1024**3, 2),
        "used_pct": round(du.used / du.total * 100, 1) if du.total else None,
    }

    # 内存 / load（Linux 读 /proc，其它平台降级）
    mem = _read_meminfo()
    if mem:
        result["memory"] = mem
    load = _read_loadavg()
    if load:
        result["loadavg"] = load

    # 文件句柄
    fd = _read_fd_usage()
    if fd:
        result["file_descriptors"] = fd

    # TCP 连接统计
    result["tcp"] = _read_tcp_states()

    disk_pct = result["disk"]["used_pct"]
    mem_pct = (result.get("memory") or {}).get("used_pct")
    parts = [f"disk={disk_pct}%"]
    if mem_pct is not None:
        parts.append(f"mem={mem_pct}%")
    if fd:
        parts.append(f"fd={fd['used_pct']}%")
    return {"summary": " ".join(parts), **result}


def _read_meminfo() -> dict[str, Any] | None:
    try:
        with open("/proc/meminfo") as f:
            kv = {}
            for line in f:
                k, _, rest = line.partition(":")
                kv[k.strip()] = int(rest.strip().split()[0])
        total = kv.get("MemTotal", 0)
        avail = kv.get("MemAvailable", kv.get("MemFree", 0))
        if not total:
            return None
        return {
            "total_gb": round(total / 1024**2, 2),
            "available_gb": round(avail / 1024**2, 2),
            "used_pct": round((1 - avail / total) * 100, 1),
        }
    except (OSError, ValueError, IndexError):
        return None


def _read_loadavg() -> dict[str, float] | None:
    try:
        with open("/proc/loadavg") as f:
            parts = f.read().split()
        return {"1m": float(parts[0]), "5m": float(parts[1]), "15m": float(parts[2])}
    except (OSError, ValueError, IndexError):
        return None


def _read_fd_usage() -> dict[str, Any] | None:
    try:
        with open("/proc/sys/fs/file-nr") as f:
            allocated, _, maximum = (int(x) for x in f.read().split())
        if not maximum:
            return None
        return {
            "allocated": allocated,
            "maximum": maximum,
            "used_pct": round(allocated / maximum * 100, 1),
        }
    except (OSError, ValueError):
        return None


def _read_tcp_states() -> dict[str, int]:
    """统计 TIME_WAIT / ESTABLISHED / CLOSE_WAIT 数量 —— 排 ulimit/TIME_WAIT 问题要用。"""
    states = {
        "01": "ESTABLISHED",
        "02": "SYN_SENT",
        "03": "SYN_RECV",
        "04": "FIN_WAIT1",
        "05": "FIN_WAIT2",
        "06": "TIME_WAIT",
        "07": "CLOSE",
        "08": "CLOSE_WAIT",
        "09": "LAST_ACK",
        "0A": "LISTEN",
    }
    counts: dict[str, int] = {}
    for path in ("/proc/net/tcp", "/proc/net/tcp6"):
        try:
            with open(path) as f:
                next(f, None)
                for line in f:
                    parts = line.split()
                    if len(parts) < 4:
                        continue
                    name = states.get(parts[3], "OTHER")
                    counts[name] = counts.get(name, 0) + 1
        except OSError:
            continue
    return counts


# ═══════════════════ L0: RAG 检索 ═══════════════════
@tool(
    "search_ops_runbook",
    "在运维知识库中做混合检索（BM25 + 向量 + Rerank），返回带出处的 SOP 片段。",
    "L0",
    parameters={
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "报错码或自然语言问题"},
            "top_k": {"type": "integer", "default": 5},
        },
        "required": ["query"],
    },
)
async def search_ops_runbook(query: str, top_k: int = 5) -> dict[str, Any]:
    from app.rag.retriever import retrieve

    hits = await retrieve(query, top_k=top_k)
    if not hits:
        return {"summary": "知识库无命中（准备拒答）", "hits": [], "rejected": True}
    top = hits[0]
    return {
        "summary": f"{len(hits)} 条命中，最高分 {top['score']:.3f} 来源 {top['citation']}",
        "hits": hits,
        "rejected": bool(top.get("rejected")),
    }


# ═══════════════════ L2: 重启容器 ═══════════════════
@tool(
    "restart_container",
    "重启指定容器（高危，需人工审批）。",
    "L2",
    parameters={
        "type": "object",
        "properties": {"service_name": {"type": "string"}},
        "required": ["service_name"],
    },
    concurrency_safe=False,
    action_type="restart_container",
    semantics="reversible",
)
async def restart_container(service_name: str) -> dict[str, Any]:
    # 白名单：只允许重启配置里列出的服务，绝不接受任意 shell 字符串
    allowed = {
        s.strip()
        for s in os.getenv("AIOPS_RESTARTABLE_SERVICES", settings.newapi_container).split(",")
        if s.strip()
    }
    if service_name not in allowed:
        raise ToolError(
            "not_allowed",
            f"{service_name} 不在可重启白名单内（{', '.join(sorted(allowed))}）",
        )
    if not settings.execution_allowed:
        return {
            "summary": f"[DRY-RUN] 本应重启 {service_name}（execute_mode={settings.execute_mode}）",
            "dry_run": True,
            "service": service_name,
        }
    if not shutil.which("docker"):
        raise ToolError("no_docker", "本机无 docker CLI")
    proc = await asyncio.create_subprocess_exec(
        "docker", "restart", "--time", "10", service_name,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
    )
    out, _ = await asyncio.wait_for(proc.communicate(), timeout=60)
    text = out.decode("utf-8", "replace").strip()
    if proc.returncode != 0:
        raise ToolError("restart_failed", text[:400] or "docker restart 失败")
    return {"summary": f"容器 {service_name} 已重启", "service": service_name, "output": text}


# ═══════════════════ 别名注册（文档中标 [L0] 的同义工具） ═══════════════════
@tool(
    "rag_search",
    "search_ops_runbook 的别名，供模型按文档命名调用。",
    "L0",
    parameters={
        "type": "object",
        "properties": {"query": {"type": "string"}, "top_k": {"type": "integer", "default": 5}},
        "required": ["query"],
    },
)
async def rag_search(query: str, top_k: int = 5) -> dict[str, Any]:
    return await search_ops_runbook(query=query, top_k=top_k)


def _dump(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, default=str)
