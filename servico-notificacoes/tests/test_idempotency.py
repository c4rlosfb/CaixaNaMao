"""Testes das implementações de IdempotencyStore (memória, Redis e fallback degradado)."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.idempotency import InMemoryIdempotencyStore, RedisIdempotencyStore

pytestmark = pytest.mark.asyncio


async def test_in_memory_store_respeita_ttl_e_limite_maximo(monkeypatch) -> None:
    relogio = [1000.0]
    monkeypatch.setattr("app.idempotency.time.monotonic", lambda: relogio[0])

    store = InMemoryIdempotencyStore(max_items=2)
    assert await store.ja_processado("e1") is False
    assert await store.marcar_processado("e1", ttl_segundos=10) is True
    assert await store.marcar_processado("e1", ttl_segundos=10) is False
    assert await store.ja_processado("e1") is True

    # Limite max_items=2 despeja a chave mais antiga (e1) ao inserir e2 e e3
    await store.marcar_processado("e2", ttl_segundos=10)
    await store.marcar_processado("e3", ttl_segundos=10)
    assert await store.ja_processado("e1") is False
    assert await store.ja_processado("e2") is True
    assert await store.ja_processado("e3") is True

    # Após expirar TTL, e2 e e3 expiram
    relogio[0] += 11.0
    assert await store.ja_processado("e2") is False
    assert await store.ja_processado("e3") is False


async def test_redis_store_usa_set_nx_ex_e_degrada_para_memoria_em_queda() -> None:
    redis_mock = AsyncMock()
    redis_mock.exists = AsyncMock(return_value=0)
    redis_mock.set = AsyncMock(return_value=True)
    redis_mock.ping = AsyncMock(return_value=True)
    redis_mock.aclose = AsyncMock()

    store = RedisIdempotencyStore(redis_mock)
    assert await store.ping() is True
    assert await store.ja_processado("ev-1") is False
    assert await store.marcar_processado("ev-1", ttl_segundos=345600) is True

    redis_mock.set.assert_awaited_once_with("notif:event:ev-1", "1", nx=True, ex=345600)

    # Simula queda do Redis: fallback em memória continua protegendo contra duplicata
    redis_mock.exists = AsyncMock(side_effect=RedisConnectionError("redis fora"))
    redis_mock.set = AsyncMock(side_effect=RedisConnectionError("redis fora"))
    redis_mock.ping = AsyncMock(side_effect=RedisConnectionError("redis fora"))

    assert await store.ping() is False
    assert await store.ja_processado("ev-1") is True
    assert await store.marcar_processado("ev-2", ttl_segundos=60) is True
    assert await store.ja_processado("ev-2") is True
    await store.close()
    redis_mock.aclose.assert_awaited_once()
