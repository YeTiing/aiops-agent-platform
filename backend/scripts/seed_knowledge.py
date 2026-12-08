"""初始化知识库：扫描 knowledge/ 入库。

用法（在 backend 目录下）：
    python -m scripts.seed_knowledge
    python -m scripts.seed_knowledge --force      # 强制重新切片与向量化
    python -m scripts.seed_knowledge --dir ../knowledge
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s %(message)s")


async def main() -> int:
    parser = argparse.ArgumentParser(description="初始化 AIOps 知识库")
    parser.add_argument("--dir", default=None, help="知识库目录，默认取 settings.knowledge_dir")
    parser.add_argument("--force", action="store_true", help="忽略内容指纹强制重建")
    args = parser.parse_args()

    from app.config import settings
    from app.db import dispose_db, init_db
    from app.mcp_servers import load_all_tools
    from app.rag.ingest import ingest_directory

    load_all_tools()
    await init_db()

    target = args.dir or settings.knowledge_path
    print(f"知识库目录: {target}")
    if not os.path.isdir(target):
        print(f"错误：目录不存在。请检查 KNOWLEDGE_DIR 配置（当前=.env 的 {settings.knowledge_dir}）")
        await dispose_db()
        return 1
    print(f"嵌入后端  : {'远端 ' + settings.embedding_model if settings.embedding_base_url else '本地哈希降级（未配 EMBEDDING_BASE_URL）'}")
    print(f"向量维度  : {settings.embedding_dim}")
    print(f"切片上限  : {settings.rag_chunk_max_chars} 字符\n")

    stats = await ingest_directory(target, force=args.force)

    print("─" * 52)
    print(f"扫描文件  : {stats.scanned}")
    print(f"新建      : {stats.created}")
    print(f"更新      : {stats.updated}")
    print(f"跳过(未变): {stats.skipped}")
    print(f"失败      : {stats.failed}")
    print(f"写入切片  : {stats.chunks_written}")
    if stats.errors:
        print("\n错误明细:")
        for e in stats.errors:
            print(f"  - {e}")

    await dispose_db()
    return 0 if stats.failed == 0 else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
