"""FastAPI 入口。

- lifespan：初始化 DB、工具注册、checkpointer、可选知识库自举
- /metrics：平台自身指标
- /healthz：健康检查
"""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.api import approvals, chat, incidents, metrics_api, webhook
from app.config import settings

logging.basicConfig(
    level=getattr(logging, settings.log_level.upper(), logging.INFO),
    format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
)
log = logging.getLogger("aiops")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    from app.agent.graph import close_checkpointer, init_checkpointer
    from app.db import dispose_db, init_db
    from app.mcp_servers import load_all_tools
    from app.mcp_servers.newapi_mcp import dispose_engine
    from app.mcp_servers.registry import REGISTRY
    from app.redis_client import close_kv

    load_all_tools()
    log.info("registered %d tools", len(REGISTRY.all()))

    await init_db()
    await init_checkpointer()

    if settings.is_dev:
        # dev 自动灌一次知识库，保证开箱可查
        try:
            from app.rag.ingest import ingest_directory

            stats = await ingest_directory()
            if stats.failed:
                log.error("kb bootstrap FAILED: %s", (stats.errors or [])[:3])
            else:
                log.info("kb bootstrap: %s", stats.as_dict())
        except Exception as exc:  # noqa: BLE001
            log.warning("kb bootstrap skipped: %s", exc)

    log.info(
        "AIOps ready | env=%s execute_mode=%s kill_switch=%s llm=%s",
        settings.aiops_env,
        settings.execute_mode,
        settings.kill_switch,
        "on" if settings.llm_api_key else "off(rule-mode)",
    )

    # 审批超时巡检（文档 5.1：L2 15 分钟未审批自动拒绝）
    from app.services.approval_sweeper import approval_sweeper

    stop_sweeper = asyncio.Event()
    sweeper_task = asyncio.create_task(approval_sweeper(stop_sweeper))

    try:
        yield
    finally:
        stop_sweeper.set()
        try:
            await asyncio.wait_for(sweeper_task, timeout=5)
        except (TimeoutError, asyncio.CancelledError):
            sweeper_task.cancel()

        from app.api.webhook import drain_background

        try:
            drained = await drain_background(timeout=20)
            if drained:
                log.info("drained %d background incident tasks", drained)
        except Exception as exc:  # noqa: BLE001
            log.warning("drain background failed: %s", exc)

        await close_checkpointer()
        await dispose_engine()
        await close_kv()
        await dispose_db()
        log.info("AIOps shutdown complete")


app = FastAPI(
    title="AIOps Agent Platform",
    version="0.1.0",
    description="通用 AIOps 智能监控排障与分级自愈平台",
    lifespan=lifespan,
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"] if settings.is_dev else ["http://localhost:18080"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(webhook.router)
app.include_router(chat.router)
app.include_router(approvals.router)
app.include_router(incidents.router)
app.include_router(metrics_api.router)


@app.get("/healthz")
async def healthz() -> dict[str, Any]:
    from app.agent.llm import llm_available
    from app.mcp_servers.registry import REGISTRY
    from app.rag.embedder import embedding_status

    return {
        "status": "ok",
        "env": settings.aiops_env,
        "execute_mode": settings.execute_mode,
        "kill_switch": settings.kill_switch,
        "llm": {
            "available": llm_available(),
            "base_url": settings.llm_base_url,
            "model": settings.llm_model,
            "mode": "llm" if llm_available() else "rule-fallback",
        },
        "embedding": embedding_status(),
        "tools": len(REGISTRY.all()),
    }
