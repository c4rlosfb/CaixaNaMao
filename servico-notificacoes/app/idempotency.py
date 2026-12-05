"""Armazenamento de idempotência para consumo at-least-once do AWS SQS (ADR-005).

Filas SQS Standard garantem entrega *at-least-once* e podem reentregar a mesma
mensagem. Cada evento carrega um `event_id` único; antes de disparar efeitos
externos, o consumidor consulta esta camada e só grava a chave após o despacho
bem-sucedido da notificação.

Implementações:
- `InMemoryIdempotencyStore`: cache em memória limitado (LRU + TTL), ideal para
  testes unitários e fallback degradado.
- `RedisIdempotencyStore`: gravação distribuída `SET notif:event:{id} 1 NX EX ttl`
  no Redis (TTL padrão de 4 dias, igual à retenção das filas SQS), com fallback
  gracioso para memória caso o Redis fique temporariamente indisponível
  (notificações são não-críticas, ao contrário dos locks de estoque do ADR-004).
"""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from typing import Protocol, runtime_checkable

import redis.asyncio as aioredis
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)


@runtime_checkable
class IdempotencyStore(Protocol):
    """Contrato de deduplicação de eventos por `event_id`."""

    async def ja_processado(self, event_id: str) -> bool: ...

    async def marcar_processado(self, event_id: str, ttl_segundos: int) -> bool: ...

    async def ping(self) -> bool: ...

    async def close(self) -> None: ...


class InMemoryIdempotencyStore:
    """Armazenamento em memória com expiração por TTL e limite máximo de chaves."""

    def __init__(self, max_items: int = 10000) -> None:
        self._max_items = max_items
        self._chaves: OrderedDict[str, float] = OrderedDict()

    def _limpar_expiradas(self, agora: float) -> None:
        expiradas = [k for k, exp in self._chaves.items() if exp <= agora]
        for chave in expiradas:
            self._chaves.pop(chave, None)

    async def ja_processado(self, event_id: str) -> bool:
        agora = time.monotonic()
        exp = self._chaves.get(event_id)
        if exp is None:
            return False
        if exp <= agora:
            self._chaves.pop(event_id, None)
            return False
        self._chaves.move_to_end(event_id)
        return True

    async def marcar_processado(self, event_id: str, ttl_segundos: int) -> bool:
        agora = time.monotonic()
        self._limpar_expiradas(agora)
        if event_id in self._chaves:
            self._chaves.move_to_end(event_id)
            return False
        while len(self._chaves) >= self._max_items:
            self._chaves.popitem(last=False)
        self._chaves[event_id] = agora + ttl_segundos
        return True

    async def ping(self) -> bool:
        return True

    async def close(self) -> None:
        return None


class RedisIdempotencyStore:
    """Idempotência distribuída via Redis (`SET NX EX`) com fallback em memória."""

    def __init__(
        self,
        redis_client: aioredis.Redis,
        *,
        prefixo: str = "notif:event:",
        fallback_max_items: int = 10000,
    ) -> None:
        self._redis = redis_client
        self._prefixo = prefixo
        self._fallback = InMemoryIdempotencyStore(max_items=fallback_max_items)

    def _chave(self, event_id: str) -> str:
        return f"{self._prefixo}{event_id}"

    async def ja_processado(self, event_id: str) -> bool:
        if await self._fallback.ja_processado(event_id):
            return True
        try:
            existe = await self._redis.exists(self._chave(event_id))
            return bool(existe)
        except RedisError as exc:
            logger.warning(
                "Redis indisponível na checagem de idempotência (event_id=%s): %s — "
                "usando fallback em memória",
                event_id,
                exc,
            )
            return False

    async def marcar_processado(self, event_id: str, ttl_segundos: int) -> bool:
        try:
            gravado = await self._redis.set(
                self._chave(event_id),
                "1",
                nx=True,
                ex=ttl_segundos,
            )
            # Mantém espelho no fallback para absorver oscilações breves do Redis.
            await self._fallback.marcar_processado(event_id, ttl_segundos)
            return bool(gravado)
        except RedisError as exc:
            logger.warning(
                "Redis indisponível ao registrar idempotência (event_id=%s): %s — "
                "registrado apenas no fallback em memória",
                event_id,
                exc,
            )
            return await self._fallback.marcar_processado(event_id, ttl_segundos)

    async def ping(self) -> bool:
        try:
            return bool(await self._redis.ping())
        except RedisError:
            return False

    async def close(self) -> None:
        await self._redis.aclose()
