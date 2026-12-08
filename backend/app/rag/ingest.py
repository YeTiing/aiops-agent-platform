"""文档入库：扫描 knowledge/ 目录，结构化切片 + 向量化 + 幂等 upsert。

幂等策略：以 source_path 为唯一键，对比 content_sha；
内容未变则跳过（不重新 embedding，省费用与时间）。
"""

from __future__ import annotations

import hashlib
import logging
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import delete, select

from app.config import settings
from app.db import session_scope
from app.models.orm import RagChunk, RagDocument
from app.rag.chunker import Chunk, chunk_file
from app.rag.embedder import embed_texts, embedding_status

log = logging.getLogger(__name__)

SUPPORTED_SUFFIXES = {".md", ".markdown", ".txt"}


@dataclass
class IngestStats:
    scanned: int = 0
    created: int = 0
    updated: int = 0
    skipped: int = 0
    failed: int = 0
    chunks_written: int = 0
    errors: list[str] | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "scanned": self.scanned,
            "created": self.created,
            "updated": self.updated,
            "skipped": self.skipped,
            "failed": self.failed,
            "chunks_written": self.chunks_written,
            "errors": self.errors or [],
        }


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _doc_id(path: str) -> str:
    return "doc_" + hashlib.sha1(path.encode("utf-8")).hexdigest()[:24]


def iter_files(root: str) -> list[Path]:
    base = Path(root)
    if not base.exists():
        return []
    return sorted(
        p for p in base.rglob("*") if p.is_file() and p.suffix.lower() in SUPPORTED_SUFFIXES
    )


async def ingest_file(path: Path, root: str, *, force: bool = False) -> tuple[str, int]:
    """入库单文件。返回 (状态, chunk 数)。状态：created/updated/skipped/failed。"""
    rel = os.path.relpath(path, root).replace("\\", "/")
    raw = path.read_text(encoding="utf-8", errors="replace")
    digest = _sha(raw)

    async with session_scope() as session:
        existing = (
            await session.execute(
                select(RagDocument).where(RagDocument.source_path == str(path))
            )
        ).scalar_one_or_none()

        if existing is not None and existing.content_sha == digest and not force:
            return "skipped", 0

        chunks: list[Chunk] = chunk_file(
            rel, raw, max_chars=settings.rag_chunk_max_chars
        )
        if not chunks:
            return "skipped", 0

        vectors = await embed_texts([c.content for c in chunks])

        title = _derive_title(raw, rel)
        category = chunks[0].meta.get("category", "general")
        service = chunks[0].meta.get("service", "")

        if existing is None:
            doc = RagDocument(
                id=_doc_id(str(path)),
                title=title,
                source_path=str(path),
                category=category,
                service=service or None,
                tags=[],
                version=1,
                content_sha=digest,
                updated_at=datetime.now(UTC),
            )
            session.add(doc)
            status = "created"
        else:
            doc = existing
            doc.title = title
            doc.category = category
            doc.service = service or None
            doc.version += 1
            doc.content_sha = digest
            doc.updated_at = datetime.now(UTC)
            await session.execute(
                delete(RagChunk).where(RagChunk.document_id == doc.id)
            )
            status = "updated"

        await session.flush()

        for chunk, vec in zip(chunks, vectors, strict=True):
            session.add(
                RagChunk(
                    id=chunk.id,
                    document_id=doc.id,
                    heading_path=chunk.heading_path,
                    ordinal=chunk.ordinal,
                    content=chunk.content,
                    error_codes=chunk.error_codes,
                    meta=chunk.meta,
                    token_len=chunk.token_len,
                    embedding=vec,
                    updated_at=datetime.now(UTC),
                )
            )
        return status, len(chunks)


def _derive_title(raw: str, rel: str) -> str:
    for line in raw.splitlines():
        if line.startswith("# "):
            return line[2:].strip()
    return Path(rel).stem


async def ingest_directory(
    root: str | None = None, *, force: bool = False
) -> IngestStats:
    root = root or settings.knowledge_path
    stats = IngestStats(errors=[])
    files = iter_files(root)
    stats.scanned = len(files)

    # 目录不存在时**不能静默返回 0**：那会表现为"检索总是无命中"，
    # 排查时极易误解为语料/算法问题。这里显式暴露。
    if not os.path.isdir(root):
        msg = f"知识库目录不存在: {root}（检查 KNOWLEDGE_DIR 配置与启动目录）"
        log.error(msg)
        stats.failed += 1
        stats.errors.append(msg)  # type: ignore[union-attr]
        return stats
    if stats.scanned == 0:
        msg = f"知识库目录 {root} 下没有 .md/.txt 文档"
        log.warning(msg)
        stats.errors.append(msg)  # type: ignore[union-attr]

    for path in files:
        try:
            status, n = await ingest_file(path, root, force=force)
        except Exception as exc:  # noqa: BLE001
            stats.failed += 1
            msg = f"{path.name}: {type(exc).__name__}: {exc}"
            stats.errors.append(msg)  # type: ignore[union-attr]
            log.exception("ingest failed for %s", path)
            continue

        stats.chunks_written += n
        if status == "created":
            stats.created += 1
        elif status == "updated":
            stats.updated += 1
        else:
            stats.skipped += 1

    log.info("ingest done: %s", stats.as_dict())

    # 入库结束后显式报告向量空间：哈希降级与远程向量**不可混用**，
    # 混了检索会明显退化（且不会报错）。这是必须在日志与 healthz 里可见的关键状态。
    status = embedding_status()
    if status["mode"] != "remote":
        log.warning(
            "向量空间 = %s（非语义）。若库内原本是远程向量，请先清空 rag_chunks 再重建，"
            "否则两套空间混在一起会导致检索退化。原因: %s",
            status["mode"],
            status["reason"],
        )
    return stats


async def ingest_text(
    title: str,
    content: str,
    *,
    source_path: str | None = None,
    category: str = "postmortem",
    service: str = "postmortem",
) -> str:
    """直接入库一段文本（复盘回流用）。返回 document_id。"""
    path = source_path or f"inline://{_sha(title)[:16]}"
    digest = _sha(content)

    async with session_scope() as session:
        existing = (
            await session.execute(
                select(RagDocument).where(RagDocument.source_path == path)
            )
        ).scalar_one_or_none()

        chunks = chunk_file(path, content, max_chars=settings.rag_chunk_max_chars)
        vectors = await embed_texts([c.content for c in chunks]) if chunks else []

        if existing is None:
            doc = RagDocument(
                id=_doc_id(path),
                title=title,
                source_path=path,
                category=category,
                service=service,
                tags=[],
                version=1,
                content_sha=digest,
                updated_at=datetime.now(UTC),
            )
            session.add(doc)
        else:
            doc = existing
            doc.title = title
            doc.content_sha = digest
            doc.version += 1
            doc.updated_at = datetime.now(UTC)
            await session.execute(delete(RagChunk).where(RagChunk.document_id == doc.id))

        await session.flush()
        for chunk, vec in zip(chunks, vectors, strict=True):
            session.add(
                RagChunk(
                    id=chunk.id,
                    document_id=doc.id,
                    heading_path=chunk.heading_path,
                    ordinal=chunk.ordinal,
                    content=chunk.content,
                    error_codes=chunk.error_codes,
                    meta={**chunk.meta, "category": category, "service": service},
                    token_len=chunk.token_len,
                    embedding=vec,
                    updated_at=datetime.now(UTC),
                )
            )
        return doc.id
