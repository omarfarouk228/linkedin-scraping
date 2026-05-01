import json
import logging
from abc import ABC, abstractmethod
from datetime import datetime, timedelta
from typing import Any, Dict, Optional, Tuple

logger = logging.getLogger(__name__)


class BaseCache(ABC):
    @abstractmethod
    async def get(self, key: str) -> Optional[Dict[str, Any]]: ...

    @abstractmethod
    async def set(self, key: str, value: Dict[str, Any], ttl: int) -> None: ...

    @abstractmethod
    async def delete(self, key: str) -> None: ...


class MemoryCache(BaseCache):
    """Cache en mémoire avec TTL — fallback si Redis est indisponible."""

    def __init__(self) -> None:
        self._store: Dict[str, Tuple[Dict[str, Any], datetime]] = {}

    async def get(self, key: str) -> Optional[Dict[str, Any]]:
        entry = self._store.get(key)
        if entry is None:
            return None
        value, expires_at = entry
        if datetime.utcnow() > expires_at:
            del self._store[key]
            return None
        return value

    async def set(self, key: str, value: Dict[str, Any], ttl: int) -> None:
        self._store[key] = (value, datetime.utcnow() + timedelta(seconds=ttl))

    async def delete(self, key: str) -> None:
        self._store.pop(key, None)


class RedisCache(BaseCache):
    """Cache Redis asynchrone."""

    def __init__(self, client: Any) -> None:
        self._client = client

    async def get(self, key: str) -> Optional[Dict[str, Any]]:
        data = await self._client.get(key)
        return json.loads(data) if data else None

    async def set(self, key: str, value: Dict[str, Any], ttl: int) -> None:
        await self._client.setex(key, ttl, json.dumps(value, ensure_ascii=False))

    async def delete(self, key: str) -> None:
        await self._client.delete(key)


class CacheManager:
    """Initialise et expose le cache (Redis ou mémoire en fallback)."""

    _instance: Optional[BaseCache] = None

    @classmethod
    async def initialize(cls, redis_url: str) -> None:
        try:
            import redis.asyncio as aioredis

            client = aioredis.from_url(redis_url, decode_responses=True)
            await client.ping()
            cls._instance = RedisCache(client)
            logger.info("Cache Redis connecté : %s", redis_url)
        except Exception as exc:
            logger.warning("Redis indisponible (%s) — fallback mémoire", exc)
            cls._instance = MemoryCache()

    @classmethod
    def get_cache(cls) -> BaseCache:
        if cls._instance is None:
            logger.warning("Cache non initialisé — utilisation du cache mémoire")
            cls._instance = MemoryCache()
        return cls._instance

    @classmethod
    async def close(cls) -> None:
        if isinstance(cls._instance, RedisCache):
            await cls._instance._client.aclose()
