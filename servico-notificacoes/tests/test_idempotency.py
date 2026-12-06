"""Testes das implementações de IdempotencyStore (claim atômico, Redis + Lua e fallback)."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from redis.exceptions import ConnectionError as RedisConnectionError

from app.idempotency import InMemoryIdempotencyStore, RedisIdempotencyStore

pytestmark = pytest.mark.asyncio


async def test_in_memory_store_claim_atomico_confirmar_liberar_ttl_e_limite(monkeypatch) -> None:
    relogio = [1000.0]
    monkeypatch.setattr("app.idempotency.time.monotonic", lambda: relogio[0])

    store = InMemoryIdempotencyStore(max_items=2)
    assert await store.ja_processado("e1") is False

    # Claim atômico vence apenas 1 vez
    assert await store.adquirir_processamento("e1", "tok-1", ttl_segundos=10) is True
    assert await store.adquirir_processamento("e1", "tok-2", ttl_segundos=10) is False

    # Liberar com token errado não libera o claim do dono
    await store.liberar_processamento("e1", "tok-errado")
    assert await store.ja_processado("e1") is True

    # Liberar com token correto permite novo claim (retry após falha transitória)
    await store.liberar_processamento("e1", "tok-1")
    assert await store.ja_processado("e1") is False
    assert await store.adquirir_processamento("e1", "tok-3", ttl_segundos=10) is True
    await store.confirmar_processado("e1", "tok-3", ttl_segundos=30)
    assert await store.ja_processado("e1") is True

    # Limite max_items=2 despeja a chave mais antiga (e1) ao inserir e2 e e3
    assert await store.adquirir_processamento("e2", "t2", ttl_segundos=10) is True
    assert await store.adquirir_processamento("e3", "t3", ttl_segundos=10) is True
    assert await store.ja_processado("e1") is False
    assert await store.ja_processado("e2") is True
    assert await store.ja_processado("e3") is True

    # Após expirar TTL, e2 e e3 expiram
    relogio[0] += 11.0
    assert await store.ja_processado("e2") is False
    assert await store.ja_processado("e3") is False


async def test_redis_store_claim_nx_ex_lua_e_fallback_em_queda() -> None:
    redis_mock = AsyncMock()
    redis_mock.set = AsyncMock(return_value=True)
    redis_mock.eval = AsyncMock(return_value=1)
    redis_mock.exists = AsyncMock(return_value=1)
    redis_mock.ping = AsyncMock(return_value=True)
    redis_mock.aclose = AsyncMock()

    store = RedisIdempotencyStore(redis_mock)
    assert await store.ping() is True
    assert await store.adquirir_processamento("ev-1", "tok-a", ttl_segundos=30) is True
    redis_mock.set.assert_awaited_once_with(
        "notif:event:ev-1", "processing:tok-a", nx=True, ex=30
    )

    await store.confirmar_processado("ev-1", "tok-a", ttl_segundos=345600)
    assert redis_mock.eval.await_count == 1
    assert redis_mock.eval.call_args.args[2] == "notif:event:ev-1"
    assert redis_mock.eval.call_args.args[3] == "processing:tok-a"
    assert redis_mock.eval.call_args.args[4] == "345600"

    # Simula queda do Redis: fallback em memória continua protegendo contra duplicata
    redis_mock.set = AsyncMock(side_effect=RedisConnectionError("redis fora"))
    redis_mock.eval = AsyncMock(side_effect=RedisConnectionError("redis fora"))
    redis_mock.ping = AsyncMock(side_effect=RedisConnectionError("redis fora"))

    assert await store.ping() is False
    assert await store.adquirir_processamento("ev-1", "tok-b", ttl_segundos=30) is False
    assert await store.adquirir_processamento("ev-2", "tok-c", ttl_segundos=30) is True
    await store.liberar_processamento("ev-2", "tok-c")
    assert await store.adquirir_processamento("ev-2", "tok-d", ttl_segundos=30) is True

    await store.close()
    redis_mock.aclose.assert_awaited_once()


async def test_redis_store_libera_fallback_quando_set_nx_retorna_false() -> None:
    """Se outro worker detém o claim no Redis, o fallback local não deve ficar preso por 30s."""
    redis_mock = AsyncMock()
    redis_mock.set = AsyncMock(side_effect=[False, True])
    redis_mock.exists = AsyncMock(return_value=0)
    redis_mock.aclose = AsyncMock()

    store = RedisIdempotencyStore(redis_mock)

    # 1ª tentativa: Redis recusa (outro worker está processando)
    assert await store.adquirir_processamento("ev-race", "tok-1", ttl_segundos=30) is False
    # Fallback local precisa ter sido liberado imediatamente
    assert await store._fallback.ja_processado("ev-race") is False

    # 2ª tentativa (reentrega após erro transitório no outro worker): agora vence normalmente
    assert await store.adquirir_processamento("ev-race", "tok-2", ttl_segundos=30) is True
    await store.close()
