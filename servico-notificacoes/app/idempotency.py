"""Armazenamento de idempotência atômica para consumo at-least-once do AWS SQS (ADR-005).

Filas SQS Standard garantem entrega *at-least-once* e podem entregar a mesma
mensagem simultaneamente a dois consumidores. Para eliminar a janela de corrida
check-then-act, o fluxo usa **claim atômico antes do efeito externo**:

1. `adquirir_processamento(event_id, token, ttl_processing)`:
   `SET notif:event:{event_id} processing:{token} NX EX {ttl_processing}`
   — apenas 1 consumidor vence o `NX`; entregas concorrentes recebem `False` e
   descartam sem reenviar notificação.
2. Após despacho bem-sucedido, `confirmar_processado(event_id, token, ttl_final)`:
   promove atomicamente o valor para `"done"` com TTL de 4 dias (retenção SQS).
3. Em erro transitório do canal, `liberar_processamento(event_id, token)`:
   remove atomicamente a chave via Lua **somente** se o dono ainda for
   `processing:{token}`, permitindo retry limpo pelo SQS após `VisibilityTimeout`.
"""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from typing import Protocol, runtime_checkable

import redis.asyncio as aioredis
from redis.exceptions import RedisError

logger = logging.getLogger(__name__)

_LUA_CONFIRMAR = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('SET', KEYS[1], 'done', 'EX', tonumber(ARGV[2]))
end
return 0
"""

_LUA_LIBERAR = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


@runtime_checkable
class IdempotencyStore(Protocol):
    """Contrato de claim atômico e deduplicação de eventos por `event_id`."""

    async def adquirir_processamento(
        self, event_id: str, token: str, ttl_segundos: int
    ) -> bool: ...

    async def confirmar_processado(
        self, event_id: str, token: str, ttl_segundos: int
    ) -> None: ...

    async def liberar_processamento(self, event_id: str, token: str) -> None: ...

    async def ja_processado(self, event_id: str) -> bool: ...

    async def ping(self) -> bool: ...

    async def close(self) -> None: ...


class InMemoryIdempotencyStore:
    """Armazenamento em memória com claim atômico, expiração por TTL e limite máximo."""

    def __init__(self, max_items: int = 10000) -> None:
        self._max_items = max_items
        # event_id -> (estado, expira_em_monotonic)
        self._chaves: OrderedDict[str, tuple[str, float]] = OrderedDict()

    def _limpar_expiradas(self, agora: float) -> None:
        expiradas = [k for k, (_, exp) in self._chaves.items() if exp <= agora]
        for chave in expiradas:
            self._chaves.pop(chave, None)

    async def adquirir_processamento(
        self, event_id: str, token: str, ttl_segundos: int
    ) -> bool:
        agora = time.monotonic()
        self._limpar_expiradas(agora)
        atual = self._chaves.get(event_id)
        if atual is not None and atual[1] > agora:
            self._chaves.move_to_end(event_id)
            return False
        while len(self._chaves) >= self._max_items:
            self._chaves.popitem(last=False)
        self._chaves[event_id] = (f"processing:{token}", agora + ttl_segundos)
        return True

    async def confirmar_processado(
        self, event_id: str, token: str, ttl_segundos: int
    ) -> None:
        agora = time.monotonic()
        atual = self._chaves.get(event_id)
        if atual is None or atual[0] == f"processing:{token}":
            self._chaves[event_id] = ("done", agora + ttl_segundos)
            self._chaves.move_to_end(event_id)

    async def liberar_processamento(self, event_id: str, token: str) -> None:
        atual = self._chaves.get(event_id)
        if atual is not None and atual[0] == f"processing:{token}":
            self._chaves.pop(event_id, None)

    async def ja_processado(self, event_id: str) -> bool:
        agora = time.monotonic()
        atual = self._chaves.get(event_id)
        if atual is None:
            return False
        if atual[1] <= agora:
            self._chaves.pop(event_id, None)
            return False
        self._chaves.move_to_end(event_id)
        return True

    async def ping(self) -> bool:
        return True

    async def close(self) -> None:
        return None


class RedisIdempotencyStore:
    """Idempotência distribuída atômica via Redis (`SET NX EX` + Lua) com fallback em memória."""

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

    async def adquirir_processamento(
        self, event_id: str, token: str, ttl_segundos: int
    ) -> bool:
        if not await self._fallback.adquirir_processamento(event_id, token, ttl_segundos):
            return False
        try:
            adquirido = await self._redis.set(
                self._chave(event_id),
                f"processing:{token}",
                nx=True,
                ex=ttl_segundos,
            )
            if not adquirido:
                # Outro worker já reivindicou ou finalizou este event_id no Redis;
                # libera o claim local para não bloquear uma reentrega legítima caso
                # o outro worker falhe transitoriamente e devolva a mensagem à fila.
                await self._fallback.liberar_processamento(event_id, token)
                return False
            return True
        except RedisError as exc:
            logger.warning(
                "Redis indisponível ao reivindicar event_id=%s: %s — operando com fallback em memória",
                event_id,
                exc,
            )
            return True

    async def confirmar_processado(
        self, event_id: str, token: str, ttl_segundos: int
    ) -> None:
        await self._fallback.confirmar_processado(event_id, token, ttl_segundos)
        try:
            await self._redis.eval(
                _LUA_CONFIRMAR,
                1,
                self._chave(event_id),
                f"processing:{token}",
                str(ttl_segundos),
            )
        except RedisError as exc:
            logger.warning(
                "Redis indisponível ao confirmar event_id=%s: %s — confirmado no fallback em memória",
                event_id,
                exc,
            )

    async def liberar_processamento(self, event_id: str, token: str) -> None:
        await self._fallback.liberar_processamento(event_id, token)
        try:
            await self._redis.eval(
                _LUA_LIBERAR,
                1,
                self._chave(event_id),
                f"processing:{token}",
            )
        except RedisError as exc:
            logger.warning(
                "Redis indisponível ao liberar claim de event_id=%s: %s",
                event_id,
                exc,
            )

    async def ja_processado(self, event_id: str) -> bool:
        if await self._fallback.ja_processado(event_id):
            return True
        try:
            return bool(await self._redis.exists(self._chave(event_id)))
        except RedisError:
            return False

    async def ping(self) -> bool:
        try:
            return bool(await self._redis.ping())
        except RedisError:
            return False

    async def close(self) -> None:
        await self._redis.aclose()
