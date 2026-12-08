"""Embedding / Rerank 客户端。

- 优先走 OpenAI 兼容的 /embeddings、/rerank 端点（bge-m3 / bge-reranker-v2-m3）。
- 未配置时降级为 **确定性本地哈希向量**，让 dev/test 全链路可跑通，
  且不影响生产（生产必须配 EMBEDDING_BASE_URL）。
- Embedding 结果带进程内 LRU 缓存，避免重复文档重复计费。
"""

from __future__ import annotations

import hashlib
import logging
import math
import re
from collections import OrderedDict
from typing import Any

import httpx

from app.config import settings

log = logging.getLogger(__name__)

_CACHE_MAX = 2048
_embed_cache: OrderedDict[str, list[float]] = OrderedDict()


def _cache_get(key: str) -> list[float] | None:
    if key in _embed_cache:
        _embed_cache.move_to_end(key)
        return _embed_cache[key]
    return None


def _cache_put(key: str, vec: list[float]) -> None:
    _embed_cache[key] = vec
    _embed_cache.move_to_end(key)
    while len(_embed_cache) > _CACHE_MAX:
        _embed_cache.popitem(last=False)


# ══════════════════ 本地降级向量 ══════════════════
_TOKEN_RE = re.compile(r"[\w\u4e00-\u9fff]+")


def _tokens(text: str) -> list[str]:
    out: list[str] = []
    for t in _TOKEN_RE.findall(text.lower()):
        if "\u4e00" <= t[0] <= "\u9fff":
            # 中文按 2-gram 切，缓解无分词器的问题
            out.extend(t[i : i + 2] for i in range(max(1, len(t) - 1)))
            out.append(t)
        else:
            out.append(t)
    return out


def hash_embed(text: str, dim: int | None = None) -> list[float]:
    """确定性哈希向量（dev 降级）。用 2-gram 特征 + L2 归一化，
    保证语义相近的中文片段有一定余弦相似度，足以让测试有意义。"""
    dim = dim or settings.embedding_dim
    vec = [0.0] * dim
    for tok in _tokens(text):
        h = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(h[:4], "little") % dim
        sign = 1.0 if h[4] & 1 else -1.0
        vec[idx] += sign
    norm = math.sqrt(sum(v * v for v in vec))
    if norm > 0:
        vec = [v / norm for v in vec]
    return vec


# ══════════════════ Embedding ══════════════════
async def embed_texts(texts: list[str]) -> list[list[float]]:
    if not texts:
        return []

    results: list[list[float] | None] = [_cache_get(t) for t in texts]
    missing = [i for i, r in enumerate(results) if r is None]

    if missing and settings.embedding_base_url and settings.embedding_api_key:
        try:
            vecs = await _remote_embed_batched([texts[i] for i in missing])
            for pos, idx in enumerate(missing):
                results[idx] = vecs[pos]
                _cache_put(texts[idx], vecs[pos])
        except Exception as exc:  # noqa: BLE001
            log.warning("remote embedding failed (%s), falling back to local hash", exc)
            _mark_degraded(str(exc))
            for idx in missing:
                if results[idx] is None:
                    results[idx] = hash_embed(texts[idx])
                    _cache_put(texts[idx], results[idx])  # type: ignore[arg-type]
    elif missing:
        _mark_degraded("EMBEDDING_BASE_URL / EMBEDDING_API_KEY 未配置")
        for idx in missing:
            if results[idx] is None:
                results[idx] = hash_embed(texts[idx])
                _cache_put(texts[idx], results[idx])  # type: ignore[arg-type]

    return [r if r is not None else hash_embed(t) for r, t in zip(results, texts, strict=True)]


# 降级状态：一旦发生就记住原因，供 /healthz 与启动日志显式暴露
# （ki-rag 的经验：降级必须可见，否则"检索不好用"会被误判成语料问题）
_degraded_reason: str | None = None
_degraded_once = False


def _mark_degraded(reason: str) -> None:
    global _degraded_reason, _degraded_once
    _degraded_reason = reason[:300]
    if not _degraded_once:
        _degraded_once = True
        log.error("EMBEDDING 降级为本地哈希向量：%s", _degraded_reason)


def embedding_status() -> dict[str, object]:
    """给 /healthz 用：显式告诉运维当前向量是不是真的语义向量。"""
    if settings.embedding_base_url and settings.embedding_api_key and _degraded_reason is None:
        mode = "remote"
    elif _degraded_reason is not None:
        mode = "hash-degraded"
    else:
        mode = "hash-degraded"
    return {
        "mode": mode,
        "model": settings.embedding_model if mode == "remote" else "local-hash-bigram",
        "dim": settings.embedding_dim,
        "reason": _degraded_reason,
        "semantic": mode == "remote",
    }


async def _remote_embed_batched(texts: list[str]) -> list[list[float]]:
    """按 EMBEDDING_BATCH 分片。阿里云百炼单次上限 10 条，超了直接 400。"""
    batch = max(1, settings.embedding_batch)
    out: list[list[float]] = []
    for i in range(0, len(texts), batch):
        chunk = texts[i : i + batch]
        out.extend(await _remote_embed(chunk))
    return out


async def _remote_embed(texts: list[str]) -> list[list[float]]:
    url = f"{settings.embedding_base_url.rstrip('/')}/embeddings"
    headers = {"Authorization": f"Bearer {settings.embedding_api_key}"}
    payload: dict[str, Any] = {"model": settings.embedding_model, "input": texts}
    # text-embedding-v4/v3 支持 dimensions；固定维度的模型（bge-m3、qwen3.7）
    # 传了会报 InvalidParameter，所以必须显式开关控制。
    if settings.embedding_send_dimensions:
        payload["dimensions"] = settings.embedding_dim

    async with httpx.AsyncClient(timeout=httpx.Timeout(settings.embedding_timeout)) as client:
        resp = await client.post(url, json=payload, headers=headers)
        if resp.status_code != 200:
            raise RuntimeError(f"embedding HTTP {resp.status_code}: {resp.text[:200]}")
        data = resp.json()
    items = sorted(data.get("data", []), key=lambda x: x.get("index", 0))
    vecs = [list(map(float, it["embedding"])) for it in items]
    if len(vecs) != len(texts):
        raise ValueError(f"embedding 数量不匹配: {len(vecs)} != {len(texts)}")
    dim = len(vecs[0]) if vecs else 0
    if dim != settings.embedding_dim:
        raise ValueError(
            f"embedding 维度不匹配: 模型返回 {dim}，配置 EMBEDDING_DIM={settings.embedding_dim}。"
            f"若模型支持指定维度请设 EMBEDDING_SEND_DIMENSIONS=true；"
            f"否则改维度必须重建 rag_chunks 表与向量索引。"
        )
    return vecs


async def embed_query(text: str) -> list[float]:
    return (await embed_texts([text]))[0]


# ══════════════════ Rerank ══════════════════
async def rerank(query: str, docs: list[str], top_n: int | None = None) -> list[tuple[int, float]]:
    """返回 [(原索引, 分数)]，按分数降序。

    未配置 Rerank 时退化为词面覆盖度打分（BM25 风格粗糙近似），
    这样拒答阈值在最差情况下仍然有意义，而不是恒为 0。
    """
    if not docs:
        return []

    if settings.rerank_base_url and settings.rerank_api_key:
        try:
            return await _remote_rerank(query, docs, top_n)
        except Exception as exc:  # noqa: BLE001
            log.warning("remote rerank failed (%s), falling back to lexical", exc)

    return _lexical_rerank(query, docs, top_n)


async def _remote_rerank(
    query: str, docs: list[str], top_n: int | None
) -> list[tuple[int, float]]:
    url = f"{settings.rerank_base_url.rstrip('/')}/rerank"
    headers = {"Authorization": f"Bearer {settings.rerank_api_key}"}
    payload: dict[str, Any] = {
        "model": settings.rerank_model,
        "query": query,
        "documents": docs,
        "top_n": top_n or len(docs),
    }
    async with httpx.AsyncClient(timeout=httpx.Timeout(30)) as client:
        resp = await client.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        data = resp.json()
    results = data.get("results") or data.get("data") or []
    out = [(int(r.get("index", 0)), float(r.get("relevance_score", r.get("score", 0.0)))) for r in results]
    out.sort(key=lambda x: x[1], reverse=True)
    return out


def _lexical_rerank(
    query: str, docs: list[str], top_n: int | None
) -> list[tuple[int, float]]:
    """词面覆盖度 + 精确错误码加权。分数归一到 0..1，与远程 rerank 语义尽量可比。"""
    q_tokens = set(_tokens(query))
    q_codes = set(re.findall(r"\b(?:4\d{2}|5\d{2})\b", query))
    if not q_tokens and not q_codes:
        return [(i, 0.0) for i in range(len(docs))][: top_n or len(docs)]

    scored: list[tuple[int, float]] = []
    for i, doc in enumerate(docs):
        d_tokens = set(_tokens(doc))
        if not d_tokens:
            scored.append((i, 0.0))
            continue
        inter = q_tokens & d_tokens
        coverage = len(inter) / max(1, len(q_tokens))
        # 精确错误码匹配给强加权（运维场景里 524 命中比语义接近更有价值）
        code_bonus = 0.0
        if q_codes and q_codes & set(re.findall(r"\b(?:4\d{2}|5\d{2})\b", doc)):
            code_bonus = 0.35
        score = min(1.0, coverage * 0.75 + code_bonus)
        scored.append((i, round(score, 4)))

    scored.sort(key=lambda x: x[1], reverse=True)
    return scored[: top_n or len(scored)]
