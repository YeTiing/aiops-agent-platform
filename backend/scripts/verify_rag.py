"""容器内 RAG 验证（在 backend 容器里执行）。"""

from __future__ import annotations

import asyncio
import sys

sys.path.insert(0, "/app")


async def main() -> None:
    from sqlalchemy import func, select

    from app.db import init_db, session_scope
    from app.models.orm import RagChunk, RagDocument
    from app.rag.ingest import ingest_directory
    from app.rag.retriever import retrieve

    await init_db()
    stats = await ingest_directory()
    print("ingest:", stats.as_dict())

    async with session_scope() as s:
        docs = (await s.execute(select(func.count(RagDocument.id)))).scalar()
        chunks = (await s.execute(select(func.count(RagChunk.id)))).scalar()
    print(f"DB: docs={docs} chunks={chunks}")

    for q in ["渠道被自动禁用", "磁盘打满", "502 和 504 有什么区别", "句柄太多打不开文件"]:
        hits = await retrieve(q, top_k=2)
        top = hits[0] if hits else None
        if top:
            cos = top["cosine"]
            rej = top["rejected"]
            cite = top["citation"][:44]
            print(f"  cos={cos:.3f} rej={rej} | {q} -> {cite}")
        else:
            print(f"  无命中 | {q}")


if __name__ == "__main__":
    asyncio.run(main())
