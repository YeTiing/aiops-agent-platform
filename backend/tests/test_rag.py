"""RAG 链路测试：切片、入库、混合检索、拒答。"""

from __future__ import annotations

import pytest

from app.config import settings
from app.rag.chunker import chunk_markdown
from app.rag.embedder import hash_embed

SAMPLE_DOC = """# 测试文档

## 一、现象

渠道 524 超时，`context deadline exceeded` 出现在日志里。

### 1.1 细节

- 401 表示鉴权失败
- 429 表示限流

```bash
curl -sS https://example.com/api
echo "这一行不应被切断"
```

## 二、处置

执行 `restart_container` 重试。
"""


def test_chunk_preserves_heading_path() -> None:
    chunks = chunk_markdown(SAMPLE_DOC, max_chars=1200)
    assert chunks, "文档应产出至少一个切片"
    paths = [c.heading_path for c in chunks]
    assert any("测试文档" in p for p in paths)
    assert any("现象" in p for p in paths), "二级标题应出现在 heading_path 里"


def test_chunk_extracts_error_codes() -> None:
    chunks = chunk_markdown(SAMPLE_DOC, max_chars=1200)
    codes: set[str] = set()
    for c in chunks:
        codes |= set(c.error_codes)
    assert "401" in codes
    assert "429" in codes
    assert any("context deadline exceeded" in x for x in codes)


def test_chunk_does_not_split_code_fence() -> None:
    """代码块不能被 max_chars 从中间切断（否则排查命令会被破坏）。"""
    long_code = "# 标题\n\n```bash\n" + "\n".join(f"echo step{i}" for i in range(200)) + "\n```\n"
    chunks = chunk_markdown(long_code, max_chars=200)
    for c in chunks:
        # 三反引号必须成对
        assert c.content.count("```") % 2 == 0 or "```" not in c.content


def test_chunk_id_is_stable() -> None:
    a = chunk_markdown(SAMPLE_DOC, max_chars=1200)
    b = chunk_markdown(SAMPLE_DOC, max_chars=1200)
    assert [c.id for c in a] == [c.id for c in b]


def test_hash_embed_deterministic_and_normalized() -> None:
    v1 = hash_embed("渠道自动禁用 channel auto disabled", 1024)
    v2 = hash_embed("渠道自动禁用 channel auto disabled", 1024)
    assert v1 == v2
    assert len(v1) == 1024
    norm = sum(x * x for x in v1) ** 0.5
    assert abs(norm - 1.0) < 1e-6


def test_hash_embed_similar_text_closer() -> None:
    """语义相近的中文片段余弦相似度应高于无关片段（保证测试有意义）。"""
    q = hash_embed("渠道被自动禁用怎么办", 1024)
    near = hash_embed("渠道被自动禁用时的处置流程", 1024)
    far = hash_embed("磁盘打满导致日志写不进去", 1024)

    def cos(a, b):
        return sum(x * y for x, y in zip(a, b))

    assert cos(q, near) > cos(q, far)


# ══════════════ 入库 + 检索（需要 DB） ══════════════
async def test_ingest_and_retrieve(clean_db) -> None:
    from app.rag.ingest import ingest_text
    from app.rag.retriever import retrieve

    await ingest_text(
        title="渠道自动禁用 SOP",
        content="# 渠道自动禁用\n\n## 现象\n\n渠道 status 变为 3，触发 NewAPIChannelAutoDisabled 告警。\n\n## 处置\n\n先查是否有健康备用渠道。\n",
        source_path="test/channel.md",
        category="newapi_sop",
        service="new-api",
    )
    await ingest_text(
        title="磁盘打满 SOP",
        content="# 磁盘打满\n\n## 现象\n\n磁盘使用率超过 85%，日志写不进去。\n\n## 处置\n\n清理 30 天前归档日志。\n",
        source_path="test/disk.md",
        category="linux_network",
        service="host",
    )

    hits = await retrieve("渠道自动禁用了怎么处理", top_k=3)
    assert hits, "应有命中"
    assert hits[0]["category"] == "newapi_sop"
    assert hits[0]["citation"].startswith("渠道自动禁用 SOP#")


async def test_retrieve_rejects_unrelated_query(clean_db) -> None:
    """拒答：知识库无覆盖时应标记 rejected（文档 7 节溯源与拒答）。"""
    from app.rag.ingest import ingest_text
    from app.rag.retriever import retrieve

    await ingest_text(
        title="唯一文档",
        content="# 唯一文档\n\n## 内容\n\n这里只讲磁盘清理。\n",
        source_path="test/only.md",
        category="linux_network",
    )

    hits = await retrieve("量子计算机的退相干时间如何延长", top_k=3)
    if hits:
        assert hits[0]["rejected"] is True or hits[0]["score"] < 0.5


async def test_ingest_is_idempotent(clean_db) -> None:
    from app.rag.ingest import ingest_text
    from app.rag.retriever import retrieve

    content = "# 幂等测试\n\n## 节\n\n内容不变。\n"
    await ingest_text(title="幂等", content=content, source_path="test/idem.md")
    hits1 = await retrieve("幂等测试", top_k=1)

    await ingest_text(title="幂等", content=content, source_path="test/idem.md")
    hits2 = await retrieve("幂等测试", top_k=1)

    assert len(hits1) == len(hits2)
    assert hits1[0]["chunk_id"] == hits2[0]["chunk_id"], "内容未变时 chunk id 应稳定"


async def test_ingest_directory_real_knowledge(clean_db) -> None:
    """仓库里的 knowledge/ 必须能完整入库。"""
    from app.rag.ingest import ingest_directory

    stats = await ingest_directory(settings.knowledge_path)
    assert stats.scanned > 0, "knowledge 目录应有文档"
    assert stats.failed == 0, f"入库失败: {stats.errors}"
    assert stats.chunks_written > 0


async def test_ingest_missing_dir_fails_loudly(clean_db) -> None:
    """回归：目录不存在时必须报错，不能静默返回 0。

    曾经的缺陷：KNOWLEDGE_DIR 是相对路径，从 backend/ 启动被解析成
    backend/knowledge（不存在），扫描 0 个文件且**不报任何错**，
    表现为"检索永远无命中"，排查时被误认为算法/语料问题。
    """
    from app.rag.ingest import ingest_directory

    stats = await ingest_directory("__definitely_not_exist__")
    assert stats.failed == 1
    assert stats.errors and "不存在" in stats.errors[0]
    assert stats.scanned == 0


def test_knowledge_path_is_absolute_and_exists() -> None:
    """KNOWLEDGE_DIR 无论是相对还是绝对，都必须解析到真实存在的目录。"""
    from pathlib import Path

    p = Path(settings.knowledge_path)
    assert p.is_absolute(), f"knowledge_path 必须是绝对路径，实际 {p}"
    assert p.is_dir(), f"knowledge_path 不存在: {p}"
    assert settings.knowledge_path_exists is True
