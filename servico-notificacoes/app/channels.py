"""Canais de despacho e histórico compartilhado (Redis + fallback em memória) de notificações.

Padrão Strategy (`NotificationChannel`): desacopla o processamento dos eventos
SQS dos meios de entrega (log estruturado, webhook HTTP opcional, etc.).
Em ambientes com múltiplas réplicas (issue #92), `HistoricoNotificacoes` persiste
as últimas 200 entradas em `LPUSH notif:historico` + `LTRIM 0 199` no Redis e mantém
um `deque` local como fallback transparente caso o Redis fique indisponível.
"""

from __future__ import annotations

import logging
from collections import deque
from collections.abc import Iterable
from typing import Any, Protocol, runtime_checkable

import httpx
from pydantic import ValidationError
from redis.exceptions import RedisError

from app.schemas import Notificacao, SeveridadeNotificacao, TipoNotificacao

logger = logging.getLogger(__name__)

REDIS_HISTORICO_KEY = "notif:historico"


def _filtrar_notificacoes(
    itens: Iterable[Notificacao],
    *,
    tipo: TipoNotificacao | None = None,
    severidade: SeveridadeNotificacao | None = None,
    correlation_id: str | None = None,
    limit: int = 50,
) -> list[Notificacao]:
    resultado: list[Notificacao] = []
    vistos: set[str] = set()
    for item in itens:
        if item.event_id in vistos:
            continue
        vistos.add(item.event_id)
        if tipo is not None and item.tipo != tipo:
            continue
        if severidade is not None and item.severidade != severidade:
            continue
        if correlation_id is not None and item.correlation_id != correlation_id:
            continue
        resultado.append(item)
        if len(resultado) >= limit:
            break
    return resultado


class HistoricoNotificacoes:
    """Histórico compartilhado no Redis (`notif:historico`) com fallback `deque` em memória."""

    def __init__(
        self,
        max_itens: int = 200,
        *,
        redis_client: Any | None = None,
        redis_key: str = REDIS_HISTORICO_KEY,
    ) -> None:
        self._max_itens = max_itens
        self._itens: deque[Notificacao] = deque(maxlen=max_itens)
        self._redis = redis_client
        self._redis_key = redis_key

    def registrar(self, notificacao: Notificacao) -> None:
        """Registra no buffer local em memória (síncrono / fallback)."""
        self._itens.appendleft(notificacao)

    async def registrar_async(self, notificacao: Notificacao) -> None:
        """Registra no buffer local e replica na lista compartilhada do Redis (`LPUSH` + `LTRIM`).

        Em falha do Redis, o registro permanece no fallback em memória (escopo por réplica,
        não durável após reinício ou troca de réplica).
        """
        self.registrar(notificacao)
        if self._redis is None:
            return
        try:
            pipeline_fn = getattr(self._redis, "pipeline", None)
            if callable(pipeline_fn):
                async with pipeline_fn(transaction=True) as pipe:
                    pipe.lpush(self._redis_key, notificacao.model_dump_json())
                    pipe.ltrim(self._redis_key, 0, self._max_itens - 1)
                    await pipe.execute()
            else:
                await self._redis.lpush(self._redis_key, notificacao.model_dump_json())
                await self._redis.ltrim(self._redis_key, 0, self._max_itens - 1)
        except (RedisError, OSError) as exc:
            logger.warning(
                "Redis indisponível ao gravar histórico em %s (%s) — mantido no fallback em memória",
                self._redis_key,
                exc,
            )

    def listar(
        self,
        *,
        tipo: TipoNotificacao | None = None,
        severidade: SeveridadeNotificacao | None = None,
        correlation_id: str | None = None,
        limit: int = 50,
    ) -> list[Notificacao]:
        """Lista a partir do buffer local em memória."""
        return _filtrar_notificacoes(
            self._itens,
            tipo=tipo,
            severidade=severidade,
            correlation_id=correlation_id,
            limit=limit,
        )

    async def listar_async(
        self,
        *,
        tipo: TipoNotificacao | None = None,
        severidade: SeveridadeNotificacao | None = None,
        correlation_id: str | None = None,
        limit: int = 50,
    ) -> list[Notificacao]:
        """Lista o histórico consolidado entre réplicas no Redis, caindo para memória se falhar."""
        if self._redis is None:
            return self.listar(
                tipo=tipo,
                severidade=severidade,
                correlation_id=correlation_id,
                limit=limit,
            )
        try:
            brutos = await self._redis.lrange(self._redis_key, 0, self._max_itens - 1)
        except (RedisError, OSError) as exc:
            logger.warning(
                "Redis indisponível ao ler histórico em %s (%s) — usando fallback em memória",
                self._redis_key,
                exc,
            )
            return self.listar(
                tipo=tipo,
                severidade=severidade,
                correlation_id=correlation_id,
                limit=limit,
            )

        deserializados: list[Notificacao] = []
        for raw in brutos:
            try:
                texto = raw.decode("utf-8") if isinstance(raw, bytes) else str(raw)
                deserializados.append(Notificacao.model_validate_json(texto))
            except (ValidationError, ValueError) as exc:
                logger.warning("Entrada inválida ignorada em %s: %s", self._redis_key, exc)

        return _filtrar_notificacoes(
            deserializados,
            tipo=tipo,
            severidade=severidade,
            correlation_id=correlation_id,
            limit=limit,
        )

    def total(self) -> int:
        return len(self._itens)

    async def total_async(self) -> int:
        if self._redis is None:
            return self.total()
        try:
            return int(await self._redis.llen(self._redis_key))
        except (RedisError, OSError):
            return self.total()


@runtime_checkable
class NotificationChannel(Protocol):
    """Contrato de um canal de envio de notificações."""

    async def enviar(self, notificacao: Notificacao) -> None: ...


class StructuredLogChannel:
    """Canal padrão: emite log estruturado com severidade adequada e grava no histórico."""

    def __init__(self, historico: HistoricoNotificacoes) -> None:
        self._historico = historico

    async def enviar(self, notificacao: Notificacao) -> None:
        if notificacao.severidade == SeveridadeNotificacao.CRITICAL:
            log_fn = logger.error
        elif notificacao.severidade == SeveridadeNotificacao.WARNING:
            log_fn = logger.warning
        else:
            log_fn = logger.info

        log_fn(
            "NOTIFICACAO [%s/%s] %s — %s (event_id=%s fila=%s)",
            notificacao.severidade.value,
            notificacao.tipo.value,
            notificacao.titulo,
            notificacao.mensagem,
            notificacao.event_id,
            notificacao.fila_origem,
        )
        await self._historico.registrar_async(notificacao)


class WebhookChannel:
    """Canal opcional de entrega via HTTP POST (ex.: Slack/Discord/webhook de alerta).

    Falhas de transporte ou HTTP >= 500 propagam exceção para que o consumidor
    SQS não faça ACK e permita retry/DLQ controlados pelo broker.
    """

    def __init__(
        self,
        url: str,
        *,
        timeout_segundos: float = 3.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._url = url
        self._timeout = timeout_segundos
        self._external_client = http_client

    async def enviar(self, notificacao: Notificacao) -> None:
        headers = {
            "Content-Type": "application/json",
            "X-Event-ID": notificacao.event_id,
            "X-Correlation-ID": notificacao.correlation_id,
            "X-Request-ID": notificacao.request_id,
        }
        payload = notificacao.model_dump(mode="json")

        if self._external_client is not None:
            resp = await self._external_client.post(
                self._url, json=payload, headers=headers, timeout=self._timeout
            )
            resp.raise_for_status()
            return

        async with httpx.AsyncClient(timeout=self._timeout) as client:
            resp = await client.post(self._url, json=payload, headers=headers)
            resp.raise_for_status()
