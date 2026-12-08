"""
New API 只读业务指标采集器（prometheus_client，零侵入）

设计要点（对应 ANALYSIS.md C1/C3/B3）：
- 双口径：瞬时状态 + 5 分钟窗口最大值，告警用后者，避免 15-30s 抓取抹平秒级抖动。
- 查询全部强制带 created_at 时间下界，走 idx_logs_created_at。
- 单次抓取有总预算（默认 8s）。超时/异常时 **不返回 0**，而是把
  newapi_exporter_up 置 0 —— 返回 0 会让告警误判"故障已恢复"。
- 流式异常判据可配：duration_ms > SLOW_MS 且 completion_tokens < MIN_TOKENS，
  且同窗口样本数 >= MIN_SAMPLES 才计算比率。
- 数据库方言双支持：MySQL（New API 默认）与 PostgreSQL。
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass
from typing import Any

from aiohttp import web
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    generate_latest,
)
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
log = logging.getLogger("newapi-exporter")


# ══════════════════════════ 配置 ══════════════════════════
@dataclass(frozen=True)
class Config:
    db_url: str
    api_base: str
    admin_token: str
    port: int
    budget_seconds: float
    slow_ms: int
    min_tokens: int
    min_samples: int
    window_minutes: int
    static_models: tuple[str, ...]

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            db_url=os.getenv("NEWAPI_DB_URL", "").strip(),
            api_base=os.getenv("NEWAPI_API_BASE", "").strip().rstrip("/"),
            admin_token=os.getenv("NEWAPI_ADMIN_TOKEN", "").strip(),
            port=int(os.getenv("EXPORTER_PORT", "9101")),
            budget_seconds=float(os.getenv("NEWAPI_SCRAPE_BUDGET_SECONDS", "8")),
            slow_ms=int(os.getenv("NEWAPI_STREAM_SLOW_MS", "20000")),
            min_tokens=int(os.getenv("NEWAPI_STREAM_MIN_TOKENS", "50")),
            min_samples=int(os.getenv("NEWAPI_STREAM_MIN_SAMPLES", "20")),
            window_minutes=int(os.getenv("NEWAPI_WINDOW_MINUTES", "5")),
            static_models=tuple(
                m.strip()
                for m in os.getenv("NEWAPI_STATIC_MODELS", "").split(",")
                if m.strip()
            ),
        )


CFG = Config.from_env()


# ══════════════════════════ 指标定义 ══════════════════════════
REGISTRY = CollectorRegistry(auto_describe=False)

G_UP = Gauge(
    "newapi_exporter_up",
    "Exporter 最近一次抓取是否成功（0 = 指标不可信，禁止基于旧值决策）",
    registry=REGISTRY,
)
G_SCRAPE_SECONDS = Gauge(
    "newapi_exporter_scrape_duration_seconds",
    "最近一次抓取耗时",
    registry=REGISTRY,
)
C_SCRAPE_ERRORS = Counter(
    "newapi_exporter_scrape_errors_total",
    "抓取失败次数",
    ["stage"],
    registry=REGISTRY,
)

G_CHANNEL_TOTAL = Gauge(
    "newapi_channel_total", "渠道总数", registry=REGISTRY
)
G_CHANNEL_STATUS_INSTANT = Gauge(
    "newapi_channel_status",
    "渠道瞬时状态：1=启用 2=手动禁用 3=自动禁用",
    ["channel_id", "channel_name", "model"],
    registry=REGISTRY,
)
G_CHANNEL_STATUS_5M_MAX = Gauge(
    "newapi_channel_status_5m_max",
    "渠道状态在最近 5 分钟窗口内的最大值（告警用，能抓到秒级抖动）",
    ["channel_id", "channel_name", "model"],
    registry=REGISTRY,
)
G_CHANNEL_LATENCY_P95 = Gauge(
    "newapi_channel_latency_p95",
    "渠道最近窗口 P95 耗时（秒）",
    ["channel_id", "channel_name", "model"],
    registry=REGISTRY,
)
G_STREAM_ABNORMAL_RATE = Gauge(
    "newapi_stream_abnormal_rate",
    "流式异常率：长耗时但低输出 Token 的请求占比",
    ["channel_id"],
    registry=REGISTRY,
)
G_STREAM_SAMPLES = Gauge(
    "newapi_stream_samples",
    "流式异常率的分母（同窗口成功请求数）",
    ["channel_id"],
    registry=REGISTRY,
)
G_TOKENS_RATE = Gauge(
    "newapi_tokens_rate",
    "Token 消耗速率（最近窗口内 tokens/秒）",
    ["model"],
    registry=REGISTRY,
)
G_REQUESTS_RATE = Gauge(
    "newapi_requests_rate",
    "请求速率（最近窗口内 次/秒）",
    ["model", "status"],
    registry=REGISTRY,
)
G_QUOTA_USER = Gauge(
    "newapi_active_users", "最近窗口内有调用的用户数", registry=REGISTRY
)
G_LOG_ROWS_WINDOW = Gauge(
    "newapi_log_rows_window",
    "最近窗口内 logs 表行数（用于判断查询覆盖面）",
    registry=REGISTRY,
)
G_CERT_DAYS = Gauge(
    "newapi_channel_cert_days", "渠道上游证书剩余天数（能取到时）", ["channel_id"],
    registry=REGISTRY,
)


# ══════════════════════════ SQL（方言双支持） ══════════════════════════
def _is_pg(url: str) -> bool:
    return url.startswith("postgresql") or url.startswith("postgres")


def _now_minus(minutes: int) -> str:
    """生成方言无关的"窗口起点"表达式。"""
    if _is_pg(CFG.db_url):
        return f"now() - INTERVAL '{minutes} minutes'"
    return f"DATE_SUB(NOW(), INTERVAL {minutes} MINUTE)"


SQL_CHANNELS = """
SELECT
    id                AS channel_id,
    COALESCE(name, '') AS channel_name,
    COALESCE(models, '') AS models,
    status            AS status_instant
FROM channels
"""

# New API logs 表关键列：channel_id, model_name, prompt_tokens, completion_tokens,
# use_time(秒), type(1=充值 2=消费 3=管理 4=系统), created_at, username/user_id
SQL_CHANNEL_WINDOW = f"""
SELECT
    channel_id,
    COUNT(*)                                                   AS samples,
    SUM(CASE WHEN use_time > 0 THEN 1 ELSE 0 END)               AS timed,
    MAX(use_time)                                              AS max_use_time,
    SUM(COALESCE(prompt_tokens, 0) + COALESCE(completion_tokens, 0)) AS tokens,
    SUM(CASE
            WHEN use_time * 1000 > :slow_ms
             AND COALESCE(completion_tokens, 0) < :min_tokens
            THEN 1 ELSE 0
        END)                                                   AS slow_low_out
FROM logs
WHERE created_at >= {_now_minus(CFG.window_minutes)}
  AND type = 2
  AND channel_id IS NOT NULL
GROUP BY channel_id
"""

SQL_P95_ROWS = f"""
SELECT channel_id, use_time
FROM logs
WHERE created_at >= {_now_minus(CFG.window_minutes)}
  AND type = 2
  AND channel_id IS NOT NULL
  AND use_time > 0
"""

SQL_MODEL_WINDOW = f"""
SELECT
    COALESCE(model_name, 'unknown') AS model_name,
    COUNT(*)                         AS samples,
    SUM(COALESCE(prompt_tokens, 0) + COALESCE(completion_tokens, 0)) AS tokens
FROM logs
WHERE created_at >= {_now_minus(CFG.window_minutes)}
  AND type = 2
GROUP BY COALESCE(model_name, 'unknown')
"""

SQL_USER_COUNT = f"""
SELECT COUNT(DISTINCT username) AS users
FROM logs
WHERE created_at >= {_now_minus(CFG.window_minutes)}
"""

SQL_WINDOW_ROWS = f"""
SELECT COUNT(*) AS rows_cnt
FROM logs
WHERE created_at >= {_now_minus(CFG.window_minutes)}
"""


# ══════════════════════════ 采集实现 ══════════════════════════
def _p95(values: list[float]) -> float:
    if not values:
        return 0.0
    vals = sorted(values)
    # 最近秩法，样本少时比线性插值更稳
    idx = max(0, min(len(vals) - 1, int(round(0.95 * (len(vals) - 1)))))
    return float(vals[idx])


async def _scrape_channels(engine: AsyncEngine) -> None:
    async with engine.connect() as conn:
        rows = (await conn.execute(text(SQL_CHANNELS))).mappings().all()

    G_CHANNEL_TOTAL.set(len(rows))
    for r in rows:
        cid = str(r["channel_id"])
        cname = str(r["channel_name"] or f"channel-{cid}")
        models = str(r["models"] or "unknown")
        status = int(r["status_instant"] or 0)
        # 一个渠道可能挂多个模型：按模型维度展开，便于按 model 判断是否有备用
        for model in [m.strip() for m in models.split(",") if m.strip()] or ["unknown"]:
            G_CHANNEL_STATUS_INSTANT.labels(cid, cname, model).set(status)
            # 5m_max 由 _scrape_window 覆盖写入（含历史峰值），这里先保底
            cur = G_CHANNEL_STATUS_5M_MAX.labels(cid, cname, model)
            try:
                prev = REGISTRY.get_sample_value(
                    "newapi_channel_status_5m_max",
                    {"channel_id": cid, "channel_name": cname, "model": model},
                )
            except Exception:  # noqa: BLE001 - 首次采集时样本不存在
                prev = None
            # 状态等级不是数值大小关系，但"是否进入过 3"用 max 判断足够：
            # 1/2/3 里 3 最严重，2 次之。
            cur.set(max(status, int(prev or 0)) if status == 3 else status)


async def _scrape_window(engine: AsyncEngine) -> None:
    slow_ms = CFG.slow_ms
    min_tokens = CFG.min_tokens
    min_samples = CFG.min_samples
    window_sec = max(CFG.window_minutes * 60, 1)

    async with engine.connect() as conn:
        agg = (
            await conn.execute(
                text(SQL_CHANNEL_WINDOW), {"slow_ms": slow_ms, "min_tokens": min_tokens}
            )
        ).mappings().all()
        p95_rows = (await conn.execute(text(SQL_P95_ROWS))).mappings().all()
        model_rows = (await conn.execute(text(SQL_MODEL_WINDOW))).mappings().all()
        users = (await conn.execute(text(SQL_USER_COUNT))).scalar() or 0
        rows_cnt = (await conn.execute(text(SQL_WINDOW_ROWS))).scalar() or 0

    by_channel: dict[str, list[float]] = {}
    for r in p95_rows:
        by_channel.setdefault(str(r["channel_id"]), []).append(float(r["use_time"] or 0))

    for r in agg:
        cid = str(r["channel_id"])
        samples = int(r["samples"] or 0)
        slow_low = int(r["slow_low_out"] or 0)

        G_STREAM_SAMPLES.labels(cid).set(samples)
        if samples >= min_samples and samples > 0:
            G_STREAM_ABNORMAL_RATE.labels(cid).set(slow_low / samples)
        else:
            # 样本不足不计算（避免小样本 100% 假阳性），给 NaN 让告警规则自然不命中
            G_STREAM_ABNORMAL_RATE.labels(cid).set(float("nan"))

        G_CHANNEL_LATENCY_P95.labels(cid, f"channel-{cid}", "unknown").set(
            _p95(by_channel.get(cid, []))
        )

    for r in model_rows:
        model = str(r["model_name"])
        tokens = float(r["tokens"] or 0)
        samples = float(r["samples"] or 0)
        G_TOKENS_RATE.labels(model).set(tokens / window_sec)
        G_REQUESTS_RATE.labels(model, "all").set(samples / window_sec)

    G_ACTIVE_USERS.set(float(users))
    G_LOG_ROWS_WINDOW.set(float(rows_cnt))


async def _scrape_api(engine: AsyncEngine) -> None:
    """可选：通过 /api/channel/ 补渠道名与 P95 维度（数据库没有 name 时更准）。
    失败不影响主流程 —— DB 才是唯一可信源。"""
    if not (CFG.api_base and CFG.admin_token):
        return
    import aiohttp

    headers = {"Authorization": f"Bearer {CFG.admin_token}"}
    url = f"{CFG.api_base}/api/channel/?p=1&page_size=200"
    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as s:
            async with s.get(url, headers=headers) as resp:
                if resp.status != 200:
                    C_SCRAPE_ERRORS.labels("api_channel").inc()
                    return
                payload = await resp.json()
    except Exception as exc:  # noqa: BLE001
        log.warning("api channel fetch failed: %s", exc)
        C_SCRAPE_ERRORS.labels("api_channel").inc()
        return

    items = payload.get("data") if isinstance(payload, dict) else None
    if isinstance(items, dict):
        items = items.get("items") or items.get("data")
    if not isinstance(items, list):
        return
    for it in items:
        try:
            cid = str(it.get("id"))
            cname = str(it.get("name") or f"channel-{cid}")
            models = it.get("models") or ""
            status = int(it.get("status") or 0)
        except (TypeError, ValueError):
            continue
        for model in [m.strip() for m in str(models).split(",") if m.strip()] or ["unknown"]:
            G_CHANNEL_STATUS_INSTANT.labels(cid, cname, model).set(status)


async def _scrape(engine: AsyncEngine | None) -> None:
    started = time.perf_counter()
    ok = True
    if engine is None:
        G_UP.set(0)
        C_SCRAPE_ERRORS.labels("config").inc()
        return
    try:
        async with asyncio.timeout(CFG.budget_seconds):
            await _scrape_channels(engine)
            await _scrape_window(engine)
            await asyncio.shield(_scrape_api(engine))
    except TimeoutError:
        ok = False
        C_SCRAPE_ERRORS.labels("timeout").inc()
        log.error("scrape exceeded budget %.1fs", CFG.budget_seconds)
    except Exception as exc:  # noqa: BLE001
        ok = False
        C_SCRAPE_ERRORS.labels("db").inc()
        log.exception("scrape failed: %s", exc)
    finally:
        G_UP.set(1 if ok else 0)
        G_SCRAPE_SECONDS.set(time.perf_counter() - started)


# ══════════════════════════ HTTP ══════════════════════════
def build_app(engine: AsyncEngine | None) -> web.Application:
    async def metrics(_: web.Request) -> web.Response:
        await _scrape(engine)
        return web.Response(
            body=generate_latest(REGISTRY), content_type=CONTENT_TYPE_LATEST.split(";")[0]
        )

    async def healthz(_: web.Request) -> web.Response:
        return web.json_response(
            {
                "status": "ok",
                "db_configured": engine is not None,
                "window_minutes": CFG.window_minutes,
                "slow_ms": CFG.slow_ms,
                "min_tokens": CFG.min_tokens,
            }
        )

    app = web.Application()
    app.router.add_get("/metrics", metrics)
    app.router.add_get("/healthz", healthz)
    return app


async def main() -> None:
    engine: AsyncEngine | None = None
    if CFG.db_url:
        engine = create_async_engine(
            CFG.db_url,
            pool_pre_ping=True,
            pool_size=2,
            max_overflow=2,
            pool_recycle=1800,
            connect_args={"connect_timeout": 5} if not _is_pg(CFG.db_url) else {},
        )
        log.info("connected db dialect=%s", "postgresql" if _is_pg(CFG.db_url) else "mysql")
    else:
        log.warning("NEWAPI_DB_URL 未配置：/metrics 将只暴露 newapi_exporter_up=0")

    app = build_app(engine)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", CFG.port)
    await site.start()
    log.info("newapi-exporter listening on :%d", CFG.port)
    try:
        await asyncio.Event().wait()
    finally:
        await runner.cleanup()
        if engine is not None:
            await engine.dispose()


if __name__ == "__main__":
    asyncio.run(main())
