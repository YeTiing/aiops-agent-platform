"""pytest 全局配置：dev 模式（SQLite + 内存 KV），不依赖 Docker。"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

# 必须在导入 app 之前设置
os.environ.update(
    {
        "AIOPS_ENV": "test",
        "AIOPS_AUTH_DISABLED": "true",
        "AIOPS_EXECUTE_MODE": "plan",  # 测试默认 dry-run，涉及执行的用例单独覆盖
        "AIOPS_KILL_SWITCH": "false",
        "SQLITE_PATH": str(ROOT / "data" / "test_aiops.db"),
        "KNOWLEDGE_DIR": str(ROOT.parent / "knowledge"),
        "PROMETHEUS_URL": "http://127.0.0.1:19999",  # 故意不可达，测降级
        # 测试必须离线：不调真实 LLM / 不消耗 embedding 额度。
        # 有意把 key 清空，验证"无 LLM 时规则模式仍能出报告"这条降级路径。
        "LLM_API_KEY": "",
        "LLM_BASE_URL": "http://127.0.0.1:19999/v1",
        "EMBEDDING_BASE_URL": "",
        "EMBEDDING_API_KEY": "",
        "RERANK_BASE_URL": "",
        "LARK_WEBHOOK": "",
        "VERIFY_WAIT_SECONDS": "5",
        "ALERT_DEDUP_TTL": "300",
    }
)


@pytest.fixture(scope="session")
def event_loop_policy():
    return asyncio.get_event_loop_policy()


async def _reset_db() -> None:
    """重建 schema。

    注意：Windows 下 SQLite 文件被连接持有时无法删除（PermissionError），
    所以这里只 drop/create 表，完全不碰文件。
    """
    from app.agent.graph import close_checkpointer
    from app.db import get_engine, init_db
    from app.models.orm import Base
    from app.redis_client import close_kv

    await close_checkpointer()
    await close_kv()

    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    await init_db()


@pytest.fixture(scope="session", autouse=True)
def _dispose_on_exit():
    """进程退出前尽力释放。

    注意：不能在这里 new_event_loop 去 await dispose_db —— aiosqlite 的后台线程
    绑定在已关闭的 loop 上，会导致 **pytest 进程退出时挂死**。
    各图谱用 {@link close_checkpointer} 在自己的用例里关闭。
    """
    yield


@pytest.fixture
async def clean_db():
    await _reset_db()
    yield


@pytest.fixture
async def graph_ready():
    """初始化 checkpointer 的图，并在用例结束后确保关闭连接。

    aiosqlite 的 AsyncSqliteSaver 持有非守护线程，不关闭会让 pytest 挂死，
    所以必须在同一个 event loop 里 close。
    """
    from app.agent.graph import close_checkpointer, init_checkpointer

    await init_checkpointer()
    try:
        yield
    finally:
        await close_checkpointer()
