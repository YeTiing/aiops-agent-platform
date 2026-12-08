"""Redis 客户端 + 防重/冷却封装。

dev 模式自动降级为进程内内存实现（ANALYSIS 4.2），保证无 Redis 也能跑通。
接口只暴露本项目需要的 4 个原语：set_nx / get / delete / incr，便于替换。
"""

from __future__ import annotations

import asyncio
import logging
import time
from typing import Protocol

from app.config import settings

log = logging.getLogger(__name__)


class KVBackend(Protocol):
    async def set_nx(self, key: str, value: str, ttl: int) -> bool: ...
    async def get(self, key: str) -> str | None: ...
    async def set(self, key: str, value: str, ttl: int) -> None: ...
    async def delete(self, key: str) -> None: ...
    async def incr(self, key: str, ttl: int) -> int: ...
    async def scan_keys(self, pattern: str, limit: int = 100) -> list[str]: ...
    async def close(self) -> None: ...


class MemoryBackend:
    """进程内 TTL 字典。仅用于 dev/test，不支持多进程共享。"""

    def __init__(self) -> None:
        self._data: dict[str, tuple[str, float | None]] = {}
        self._lock = asyncio.Lock()

    def _alive(self, key: str) -> tuple[str, float | None] | None:
        item = self._data.get(key)
        if item is None:
            return None
        value, exp = item
        if exp is not None and exp < time.monotonic():
            self._data.pop(key, None)
            return None
        return item

    async def set_nx(self, key: str, value: str, ttl: int) -> bool:
        async with self._lock:
            if self._alive(key) is not None:
                return False
            self._data[key] = (value, time.monotonic() + ttl if ttl else None)
            return True

    async def get(self, key: str) -> str | None:
        async with self._lock:
            item = self._alive(key)
            return item[0] if item else None

    async def set(self, key: str, value: str, ttl: int) -> None:
        async with self._lock:
            self._data[key] = (value, time.monotonic() + ttl if ttl else None)

    async def delete(self, key: str) -> None:
        async with self._lock:
            self._data.pop(key, None)

    async def incr(self, key: str, ttl: int) -> int:
        async with self._lock:
            item = self._alive(key)
            n = int(item[0]) + 1 if item else 1
            exp = item[1] if item else (time.monotonic() + ttl if ttl else None)
            self._data[key] = (str(n), exp)
            return n

    async def scan_keys(self, pattern: str, limit: int = 100) -> list[str]:
        """按 glob 模式匹配（支持 * 与 ?），与 Redis SCAN 语义对齐。"""
        import fnmatch

        out: list[str] = []
        async with self._lock:
            for key in list(self._data.keys()):
                if self._alive(key) is None:
                    continue
                if fnmatch.fnmatch(key, pattern):
                    out.append(key)
                    if len(out) >= limit:
                        break
        return out

    async def close(self) -> None:
        self._data.clear()


class RedisBackend:
    def __init__(self, url: str) -> None:
        import redis.asyncio as aioredis

        self._r = aioredis.from_url(url, encoding="utf-8", decode_responses=True)

    async def set_nx(self, key: str, value: str, ttl: int) -> bool:
        return bool(await self._r.set(key, value, nx=True, ex=ttl or None))

    async def get(self, key: str) -> str | None:
        return await self._r.get(key)

    async def set(self, key: str, value: str, ttl: int) -> None:
        await self._r.set(key, value, ex=ttl or None)

    async def delete(self, key: str) -> None:
        await self._r.delete(key)

    async def incr(self, key: str, ttl: int) -> int:
        async with self._r.pipeline(transaction=True) as pipe:
            pipe.incr(key)
            pipe.expire(key, ttl)
            res = await pipe.execute()
        return int(res[0])

    async def scan_keys(self, pattern: str, limit: int = 100) -> list[str]:
        """用 SCAN 游标遍历，绝不用 KEYS（KEYS 会阻塞整个 Redis 实例）。

        count 给一个偏大的提示值，减少往返；最多返回 limit 个。
        """
        out: list[str] = []
        cursor = 0
        while True:
            cursor, keys = await self._r.scan(cursor=cursor, match=pattern, count=500)
            out.extend(keys)
            if len(out) >= limit:
                return out[:limit]
            if cursor == 0:
                return out

    async def close(self) -> None:
        await self._r.aclose()


_backend: KVBackend | None = None


def get_kv() -> KVBackend:
    global _backend
    if _backend is None:
        if settings.is_prod:
            try:
                _backend = RedisBackend(settings.redis_url)
                log.info("redis backend: %s", settings.redis_url)
            except Exception as exc:  # noqa: BLE001
                log.error("redis init failed (%s), falling back to memory", exc)
                _backend = MemoryBackend()
        else:
            _backend = MemoryBackend()
            log.info("kv backend: in-memory (dev)")
    return _backend


async def close_kv() -> None:
    global _backend
    if _backend is not None:
        await _backend.close()
        _backend = None


# ══════════════════ 业务原语（ANALYSIS A2） ══════════════════

ALERT_DEDUP_PREFIX = "alert:dedup:"
ALERT_RESOLVED_PREFIX = "alert:resolved:"
REMEDIATE_COOLDOWN_PREFIX = "remediate:cooldown:"


async def try_acquire_alert_lock(fingerprint: str) -> bool:
    """firing 告警去重锁。resolved 不走这里（见 ANALYSIS A2）。"""
    kv = get_kv()
    return await kv.set_nx(
        f"{ALERT_DEDUP_PREFIX}{fingerprint}", "1", settings.alert_dedup_ttl
    )


async def mark_alert_resolved(fingerprint: str) -> None:
    """记录 resolved：写独立 key，同时释放 firing 锁，避免后续 firing 被误吞。"""
    kv = get_kv()
    await kv.set(f"{ALERT_RESOLVED_PREFIX}{fingerprint}", "1", settings.alert_dedup_ttl * 2)
    await kv.delete(f"{ALERT_DEDUP_PREFIX}{fingerprint}")


async def is_alert_resolved(fingerprint: str) -> bool:
    return await get_kv().get(f"{ALERT_RESOLVED_PREFIX}{fingerprint}") is not None


async def try_acquire_remediate_cooldown(target_key: str) -> bool:
    """L1 冷却锁：同一对象 30 分钟内只自动处置 1 次，防震荡死循环。"""
    kv = get_kv()
    return await kv.set_nx(
        f"{REMEDIATE_COOLDOWN_PREFIX}{target_key}", "1", settings.remediate_cooldown_ttl
    )


async def release_remediate_cooldown(target_key: str) -> None:
    """回滚后释放冷却锁，让下一次告警还能处置（否则会卡 30 分钟）。"""
    await get_kv().delete(f"{REMEDIATE_COOLDOWN_PREFIX}{target_key}")
