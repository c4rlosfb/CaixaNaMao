"""Barramento leve de eventos SSE para acompanhamento de pedidos assíncronos (Issue #95).

Combina:
1. Notificação instantânea em memória (`asyncio.Queue`) quando a mesma réplica consome
   o comando da fila SQS `caixanamao-comandos-pedidos`;
2. Sondagem curta no banco `pedidos_db` a cada intervalo (ex.: 250ms) durante a conexão
   SSE, garantindo que réplicas distintas (*Competing Consumers*) entreguem o evento
   `CONFIRMADO` em tempo real sem exigir infraestrutura extra na EC2 `t3.micro`.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncGenerator, Callable
from contextlib import AbstractAsyncContextManager
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.jwt import TokenPayload
from app.repositories.pedido_repository import PedidoRepository

ESTADOS_TERMINAIS = frozenset({"CONFIRMADO", "CANCELADO", "FALHOU"})


def formatar_sse(evento: str, dados: dict[str, Any]) -> str:
    """Formata um quadro Server-Sent Events compatível com `EventSource` do navegador."""
    return f"event: {evento}\ndata: {json.dumps(dados, default=str)}\n\n"


class PedidoEventBus:
    """Gerencia estado efêmero e assinantes SSE de pedidos enfileirados via `POST /pedidos/async`."""

    def __init__(self, max_estados: int = 2048) -> None:
        self._max_estados = max(64, max_estados)
        self._estados: OrderedDict[uuid.UUID, dict[str, Any]] = OrderedDict()
        self._assinantes: dict[uuid.UUID, set[asyncio.Queue[dict[str, Any]]]] = {}

    def _salvar_estado(self, pedido_id: uuid.UUID, dados: dict[str, Any]) -> None:
        if pedido_id in self._estados:
            self._estados.move_to_end(pedido_id)
        elif len(self._estados) >= self._max_estados:
            self._estados.popitem(last=False)
        self._estados[pedido_id] = dados

    def obter_estado_local(self, pedido_id: uuid.UUID) -> dict[str, Any] | None:
        estado = self._estados.get(pedido_id)
        return dict(estado) if estado is not None else None

    def registrar_enfileirado(
        self,
        pedido_id: uuid.UUID,
        *,
        barraca_id: uuid.UUID,
        vendedor_id: uuid.UUID,
        correlation_id: str,
    ) -> dict[str, Any]:
        atual = self._estados.get(pedido_id)
        if atual is not None and atual.get("status") in ESTADOS_TERMINAIS:
            return dict(atual)
        dados = {
            "pedido_id": str(pedido_id),
            "status": "ENFILEIRADO",
            "status_url": f"/pedidos/{pedido_id}",
            "barraca_id": str(barraca_id),
            "vendedor_id": str(vendedor_id),
            "correlation_id": correlation_id,
        }
        self._salvar_estado(pedido_id, dados)
        return dict(dados)

    def notificar_resultado(
        self,
        pedido_id: uuid.UUID,
        *,
        status: str,
        barraca_id: uuid.UUID,
        vendedor_id: uuid.UUID,
        correlation_id: str,
        total: str | None = None,
        erro: str | None = None,
        codigo_http: int | None = None,
    ) -> dict[str, Any]:
        dados: dict[str, Any] = {
            "pedido_id": str(pedido_id),
            "status": status,
            "status_url": f"/pedidos/{pedido_id}",
            "barraca_id": str(barraca_id),
            "vendedor_id": str(vendedor_id),
            "correlation_id": correlation_id,
        }
        if total is not None:
            dados["total"] = total
        if erro is not None:
            dados["erro"] = erro
        if codigo_http is not None:
            dados["codigo_http"] = codigo_http

        self._salvar_estado(pedido_id, dados)
        for fila in list(self._assinantes.get(pedido_id, ())):
            try:
                fila.put_nowait(dict(dados))
            except asyncio.QueueFull:
                pass
        return dict(dados)

    @staticmethod
    def _autorizado(current_user: TokenPayload, barraca_id: str | uuid.UUID | None) -> bool:
        if current_user.is_admin:
            return True
        if barraca_id is None or current_user.barraca_id is None:
            return False
        return str(barraca_id) == str(current_user.barraca_id)

    @staticmethod
    def _payload_publico(dados: dict[str, Any]) -> dict[str, Any]:
        return {
            k: v
            for k, v in dados.items()
            if k not in ("barraca_id", "vendedor_id")
        }

    async def consultar_pedido_persistido(
        self,
        pedido_id: uuid.UUID,
        session_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]],
    ) -> dict[str, Any] | None:
        async with session_factory() as session:
            pedido = await PedidoRepository(session).get_by_id(pedido_id)
            if pedido is None:
                return None
            status_val = (
                pedido.status.value if hasattr(pedido.status, "value") else str(pedido.status)
            )
            return {
                "pedido_id": str(pedido.id),
                "status": status_val,
                "status_url": f"/pedidos/{pedido.id}",
                "total": str(pedido.total),
                "barraca_id": str(pedido.barraca_id),
                "vendedor_id": str(pedido.vendedor_id),
            }

    async def stream_eventos(
        self,
        pedido_id: uuid.UUID,
        *,
        current_user: TokenPayload,
        session_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]],
        timeout_segundos: float = 30.0,
        poll_interval_segundos: float = 0.25,
    ) -> AsyncGenerator[str, None]:
        """Gera stream SSE até que o pedido atinja estado terminal ou o timeout expire."""
        fila: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=16)
        conjunto = self._assinantes.setdefault(pedido_id, set())
        conjunto.add(fila)

        try:
            # 1. Verifica imediatamente estado local ou banco (evita corrida se já processou)
            local = self.obter_estado_local(pedido_id)
            if local is not None and local.get("status") in ESTADOS_TERMINAIS:
                if self._autorizado(current_user, local.get("barraca_id")):
                    yield formatar_sse("pedido", self._payload_publico(local))
                return

            persistido = await self.consultar_pedido_persistido(pedido_id, session_factory)
            if persistido is not None:
                if self._autorizado(current_user, persistido.get("barraca_id")):
                    yield formatar_sse("pedido", self._payload_publico(persistido))
                return

            # 2. Emite estado inicial ENFILEIRADO enquanto aguarda o consumidor SQS
            yield formatar_sse(
                "status",
                {
                    "pedido_id": str(pedido_id),
                    "status": "ENFILEIRADO",
                    "status_url": f"/pedidos/{pedido_id}",
                },
            )

            prazo = time.monotonic() + max(0.2, timeout_segundos)
            intervalo = max(0.05, min(poll_interval_segundos, timeout_segundos))

            while time.monotonic() < prazo:
                restante = max(0.01, min(intervalo, prazo - time.monotonic()))
                try:
                    evento = await asyncio.wait_for(fila.get(), timeout=restante)
                    if not self._autorizado(current_user, evento.get("barraca_id")):
                        return
                    if evento.get("status") in ESTADOS_TERMINAIS:
                        yield formatar_sse("pedido", self._payload_publico(evento))
                        return
                    yield formatar_sse("status", self._payload_publico(evento))
                except asyncio.TimeoutError:
                    # Confere se outra réplica (Competing Consumers) já commitou no banco
                    persistido = await self.consultar_pedido_persistido(pedido_id, session_factory)
                    if persistido is not None:
                        if self._autorizado(current_user, persistido.get("barraca_id")):
                            yield formatar_sse("pedido", self._payload_publico(persistido))
                        return

            yield formatar_sse(
                "timeout",
                {
                    "pedido_id": str(pedido_id),
                    "status": "ENFILEIRADO",
                    "status_url": f"/pedidos/{pedido_id}",
                },
            )
        finally:
            assinantes = self._assinantes.get(pedido_id)
            if assinantes is not None:
                assinantes.discard(fila)
                if not assinantes:
                    self._assinantes.pop(pedido_id, None)


_pedido_event_bus: PedidoEventBus | None = None


def get_pedido_event_bus() -> PedidoEventBus:
    global _pedido_event_bus
    if _pedido_event_bus is None:
        _pedido_event_bus = PedidoEventBus()
    return _pedido_event_bus
