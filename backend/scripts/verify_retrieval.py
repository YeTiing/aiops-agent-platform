"""容器内验证：中文 2-gram 全文召回是否生效。"""

from __future__ import annotations

import asyncio
import sys

sys.path.insert(0, "/app")


async def main() -> None:
    from app.db import init_db
    from app.rag.ingest import ingest_directory
    from app.rag.retriever import _cjk_bigrams, retrieve

    await init_db()
    stats = await ingest_directory()
    print("ingest chunks:", stats.chunks_written)

    queries = [
        "渠道被自动禁用",
        "磁盘打满",
        "502 和 504 有什么区别",
        "句柄太多打不开文件",
        "流式响应中断",
    ]
    for q in queries:
        grams = _cjk_bigrams(q)[:4]
        hits = await retrieve(q, top_k=2)
        print(f"\nQ={q}")
        print(f"  grams={grams}")
        top = hits[0] if hits else None
        if top:
            print(
                f"  lex_rank={top['bm25_rank']} cos={top['cosine']:.3f} "
                f"rej={top['rejected']}"
            )
            print(f"  cite={top['citation'][:44]}")
        else:
            print("  无命中")


if __name__ == "__main__":
    asyncio.run(main())
