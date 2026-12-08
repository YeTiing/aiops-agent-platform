"""混合检索：BM25/全文 + 向量 → RRF 融合 → Rerank → Top-K。

对应文档 7 节检索链路：
- BM25（PG tsvector / SQLite LIKE 降级）精准匹配 OOMKilled、524、context deadline exceeded
- 向量语义检索覆盖"描述现象但不知道叫什么"的场景
- RRF 融合，k=60
- Rerank 取 Top-5，低于阈值显式拒答并给出原因

dev 模式（SQLite）下全文检索退化为 LIKE 打分，向量用 JSON 列 + numpy 余弦，
保证无需 pgvector 也能跑通同一套接口。
"""

from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass
from typing import Any

from sqlalchemy import select, text

from app.config import settings
from app.db import session_scope
from app.models.orm import RagChunk, RagDocument
from app.rag.embedder import embed_query, embed_texts, rerank

log = logging.getLogger(__name__)

CODE_RE = re.compile(r"\b(?:4\d{2}|5\d{2})\b")


@dataclass
class Hit:
    chunk_id: str
    document_id: str
    title: str
    source_path: str
    heading_path: str
    content: str
    category: str
    service: str
    error_codes: list[str]
    bm25_rank: int | None = None
    vec_rank: int | None = None
    rrf_score: float = 0.0
    rerank_score: float = 0.0
    cosine: float = 0.0
    score: float = 0.0
    rejected: bool = False

    @property
    def citation(self) -> str:
        """文档 7 节要求：[来源: 文档名#章节]"""
        title = self.title or self.source_path
        section = self.heading_path.split(" / ")[-1] if self.heading_path else ""
        return f"{title}#{section}" if section else title

    def as_dict(self) -> dict[str, Any]:
        return {
            "chunk_id": self.chunk_id,
            "citation": self.citation,
            "title": self.title,
            "heading_path": self.heading_path,
            "category": self.category,
            "service": self.service,
            "content": self.content,
            "error_codes": self.error_codes,
            "bm25_rank": self.bm25_rank,
            "vec_rank": self.vec_rank,
            "rrf_score": round(self.rrf_score, 6),
            "rerank_score": round(self.rerank_score, 4),
            "cosine": round(self.cosine, 4),
            "score": round(self.score, 4),
            "rejected": self.rejected,
        }


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0 or nb == 0:
        return 0.0
    return dot / (na * nb)


# ══════════════════ 候选召回 ══════════════════
async def _lexical_candidates(query: str, pool: int) -> list[tuple[str, float]]:
    """全文召回。

    PostgreSQL 的 `simple` 配置对中文**不分词**（整句当一个 token），
    因此纯中文提问在 tsquery 下几乎永远命不中。这里做两路合并：
      1) tsvector 全文（对英文错误码、OOMKilled、context deadline exceeded 有效）
      2) 中文 2-gram + LIKE 兜底（对"渠道被自动禁用"这类中文短语有效）
    SQLite 分支同样走 2-gram 打分。
    """
    codes = CODE_RE.findall(query)
    bigrams = _cjk_bigrams(query)

    async with session_scope() as session:
        if not settings.use_sqlite:
            scores: dict[str, float] = {}

            # ── 路线 1：tsvector（英文/错误码精确匹配）──
            sql_ts = text(
                """
                SELECT c.id, ts_rank(c.tsv, plainto_tsquery('simple', :q)) AS score
                FROM rag_chunks c
                WHERE c.tsv @@ plainto_tsquery('simple', :q)
                   OR c.error_codes && :codes
                ORDER BY score DESC
                LIMIT :pool
                """
            )
            try:
                rows = (
                    await session.execute(
                        sql_ts, {"q": query, "codes": codes or [""], "pool": pool}
                    )
                ).all()
                for cid, sc in rows:
                    scores[str(cid)] = max(scores.get(str(cid), 0.0), float(sc or 0))
            except Exception as exc:  # noqa: BLE001 - 首次入库前 tsv 可能为空
                log.warning("pg fulltext failed: %s", exc)

            # ── 路线 2：中文 2-gram 兜底（tsvector 对中文无效）──
            if bigrams:
                # 用 generate_series + strpos 逐 gram 统计命中数，
                # 避免 unnest(:grams) 与 ILIKE ANY 在不同驱动下的数组绑定差异。
                sql_gram = text(
                    """
                    SELECT c.id,
                           (length(lower(c.content)) - length(
                               replace(lower(c.content), :probe, '')
                           )) AS hit
                    FROM rag_chunks c
                    WHERE c.content ILIKE :pat
                    LIMIT :pool
                    """
                )
                for g in bigrams[:6]:  # 取前 6 个 gram，控制查询成本
                    try:
                        rows = (
                            await session.execute(
                                sql_gram,
                                {
                                    "probe": g.lower(),
                                    "pat": f"%{g}%",
                                    "pool": pool,
                                },
                            )
                        ).all()
                        for cid, hit in rows:
                            # hit = 该 gram 出现次数 × gram 长度
                            occ = float(hit or 0) / max(1, len(g))
                            if occ <= 0:
                                continue
                            scores[str(cid)] = max(
                                scores.get(str(cid), 0.0), occ / len(bigrams)
                            )
                    except Exception as exc:  # noqa: BLE001
                        log.warning("pg bigram fallback failed (%s): %s", g, exc)

            if not scores:
                return []
            ranked = sorted(scores.items(), key=lambda x: x[1], reverse=True)[:pool]
            return ranked

        # ── SQLite：2-gram + 关键词计数 ──
        terms = [t for t in re.split(r"\s+", query.strip()) if len(t) >= 2][:8]
        grams = bigrams or terms
        if not grams:
            return []
        stmt = select(RagChunk.id, RagChunk.content, RagChunk.error_codes).limit(pool * 4)
        rows = (await session.execute(stmt)).all()

    scored: list[tuple[str, float]] = []
    for cid, content, ecodes in rows:
        low = (content or "").lower()
        score = sum(low.count(g.lower()) for g in grams)
        score += sum(low.count(t.lower()) for t in terms) * 0.5
        if codes and set(codes) & set(ecodes or []):
            score += 5.0  # 精确错误码加权
        if score > 0:
            scored.append((str(cid), float(score)))
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored[:pool]


_CJK_RE = re.compile(r"[\u4e00-\u9fff]+")


def _cjk_bigrams(text: str) -> list[str]:
    """抽取中文连续段的 2-gram（去重、保序）。

    `simple` 分词器对中文整句当一个 token，tsquery 完全失效；
    2-gram 能在不改 PG 扩展的前提下恢复中文召回。
    """
    out: list[str] = []
    seen: set[str] = set()
    for seg in _CJK_RE.findall(text):
        if len(seg) == 1:
            grams = [seg]
        else:
            grams = [seg[i : i + 2] for i in range(len(seg) - 1)]
        for g in grams:
            if g not in seen:
                seen.add(g)
                out.append(g)
    return out[:20]


async def _vector_candidates(query: str, pool: int) -> list[tuple[str, float]]:
    """向量召回。PG 用 pgvector <=>；SQLite 在进程内算余弦。"""
    qvec = await embed_query(query)

    async with session_scope() as session:
        if not settings.use_sqlite:
            sql = text(
                """
                SELECT id, 1 - (embedding <=> CAST(:vec AS vector)) AS score
                FROM rag_chunks
                WHERE embedding IS NOT NULL
                ORDER BY embedding <=> CAST(:vec AS vector)
                LIMIT :pool
                """
            )
            vec_literal = "[" + ",".join(f"{v:.8f}" for v in qvec) + "]"
            try:
                rows = (
                    await session.execute(sql, {"vec": vec_literal, "pool": pool})
                ).all()
            except Exception as exc:  # noqa: BLE001 - 未装 pgvector 时降级
                log.warning("pgvector query failed (%s), falling back to in-process", exc)
                rows = None
            if rows is not None:
                return [(str(r[0]), float(r[1] or 0)) for r in rows]

        stmt = select(RagChunk.id, RagChunk.embedding)
        rows = (await session.execute(stmt)).all()

    scored = [
        (str(cid), _cosine(qvec, vec or []))
        for cid, vec in rows
        if vec
    ]
    scored.sort(key=lambda x: x[1], reverse=True)
    return scored[:pool]


# ══════════════════ RRF 融合 ══════════════════
def rrf_fuse(
    lexical: list[tuple[str, float]],
    vector: list[tuple[str, float]],
    k: int = 60,
) -> dict[str, float]:
    """Reciprocal Rank Fusion。"""
    scores: dict[str, float] = {}
    for rank, (cid, _) in enumerate(lexical, start=1):
        scores[cid] = scores.get(cid, 0.0) + 1.0 / (k + rank)
    for rank, (cid, _) in enumerate(vector, start=1):
        scores[cid] = scores.get(cid, 0.0) + 1.0 / (k + rank)
    return scores


# ══════════════════ 主入口 ══════════════════
async def retrieve(
    query: str,
    top_k: int | None = None,
    *,
    category: str | None = None,
) -> list[dict[str, Any]]:
    """混合检索主入口。返回 Top-K 带引用与拒答标记的结果。

    拒答规则（ANALYSIS B5）：rerank < RAG_REJECT_SCORE 且 全文无命中 → rejected=True。
    """
    top_k = top_k or settings.rag_top_k
    pool = settings.rag_candidate_pool
    query = query.strip()
    if not query:
        return []

    lexical, vector = await _gather_candidates(query, pool)
    fused = rrf_fuse(lexical, vector, settings.rag_rrf_k)
    if not fused:
        return []

    lex_rank = {cid: i for i, (cid, _) in enumerate(lexical, start=1)}
    vec_rank = {cid: i for i, (cid, _) in enumerate(vector, start=1)}
    cos_map = dict(vector)  # 原始余弦分，用于语义强命中判定

    # 取融合后的前 pool 条做 rerank（控制成本）
    ordered = sorted(fused.items(), key=lambda x: x[1], reverse=True)[:pool]
    ids = [cid for cid, _ in ordered]
    hits = await _load_hits(ids, category)
    if not hits:
        return []

    reranked = await rerank(query, [h.content for h in hits], top_n=top_k)

    out: list[Hit] = []
    for idx, score in reranked:
        if idx >= len(hits):
            continue
        h = hits[idx]
        h.rerank_score = score
        h.bm25_rank = lex_rank.get(h.chunk_id)
        h.vec_rank = vec_rank.get(h.chunk_id)
        h.rrf_score = fused.get(h.chunk_id, 0.0)
        h.cosine = round(float(cos_map.get(h.chunk_id, 0.0)), 4)
        # 最终分：rerank 为主（0.75），RRF 兜底（0.25，归一化到 0..1）
        max_rrf = max(fused.values()) or 1.0
        h.score = round(score * 0.75 + (h.rrf_score / max_rrf) * 0.25, 4)
        out.append(h)

    if not out:
        return []

    # 拒答判定（ANALYSIS B5 的修正版）
    #
    # 原设计：rerank < 阈值 且 全文无命中 → 拒答。
    # 问题：接了**真语义向量**后，"服务器空间不足写不进东西" 能用余弦命中磁盘 SOP，
    # 但远程 rerank 分数普遍偏低（0.12~0.19），于是强相关文档反被判成拒答。
    # 语义命中是有效证据，不能因为 rerank 保守就否决。
    #
    # 新判据（任一成立即不拒答）：
    #   a) rerank 分数达标
    #   b) 全文命中（精确错误码 / 关键词）
    #   c) 语义强命中：余弦 ≥ RAG_SEMANTIC_FLOOR
    top = out[0]
    lex_hit = lex_rank.get(top.chunk_id) is not None
    strong_semantic = top.cosine >= settings.rag_semantic_floor

    if (
        top.rerank_score < settings.rag_reject_score
        and not lex_hit
        and not strong_semantic
    ):
        for h in out:
            h.rejected = True
        log.info(
            "rag reject: rerank=%.3f(<%.2f) lex=%s cos=%.3f(<%.2f)",
            top.rerank_score,
            settings.rag_reject_score,
            lex_hit,
            top.cosine,
            settings.rag_semantic_floor,
        )

    return [h.as_dict() for h in out]


async def _gather_candidates(
    query: str, pool: int
) -> tuple[list[tuple[str, float]], list[tuple[str, float]]]:
    try:
        lexical = await _lexical_candidates(query, pool)
    except Exception as exc:  # noqa: BLE001
        log.warning("lexical recall failed: %s", exc)
        lexical = []
    try:
        vector = await _vector_candidates(query, pool)
    except Exception as exc:  # noqa: BLE001
        log.warning("vector recall failed: %s", exc)
        vector = []
    return lexical, vector


async def _load_hits(ids: list[str], category: str | None) -> list[Hit]:
    if not ids:
        return []
    async with session_scope() as session:
        stmt = (
            select(
                RagChunk.id,
                RagChunk.document_id,
                RagChunk.heading_path,
                RagChunk.content,
                RagChunk.error_codes,
                RagDocument.title,
                RagDocument.source_path,
                RagDocument.category,
                RagDocument.service,
            )
            .join(RagDocument, RagDocument.id == RagChunk.document_id)
            .where(RagChunk.id.in_(ids))
        )
        rows = (await session.execute(stmt)).all()

    by_id: dict[str, Hit] = {}
    for r in rows:
        cat = str(r[7] or "general")
        if category and cat != category:
            continue
        by_id[str(r[0])] = Hit(
            chunk_id=str(r[0]),
            document_id=str(r[1]),
            title=str(r[5] or ""),
            source_path=str(r[6] or ""),
            heading_path=str(r[2] or ""),
            content=str(r[3] or ""),
            category=cat,
            service=str(r[8] or ""),
            error_codes=list(r[4] or []),
        )
    return [by_id[i] for i in ids if i in by_id]
