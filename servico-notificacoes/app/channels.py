"""Canais de despacho e histórico em memória das notificações processadas.

Padrão Strategy (`NotificationChannel`): desacopla o processamento dos eventos
SQS dos meios de entrega (log estruturado, webhook HTTP opcional, etc.).
"""

from __future__ import annotations

import logging
from collections import deque
from typing import Protocol, runtime_checkable

import httpx

from app.schemas import Notificacao, SeveridadeNotificacao, TipoNotificacao

logger = logging.getLogger(__name__)


class HistoricoNotificacoes:
    """Buffer circular em memória para inspeção e demonstração via `GET /notificacoes`."""

    def __init__(self, max_itens: int = 200) -> None:
        self._itens: deque[Notificacao] = deque(maxlen=max_itens)

    def registrar(self, notificacao: Notificacao) -> None:
        self._itens.appendleft(notificacao)

    def listar(
        self,
        *,
        tipo: TipoNotificacao | None = None,
        severidade: SeveridadeNotificacao | None = None,
        correlation_id: str | None = None,
        limit: int = 50,
    ) -> list[Notificacao]:
        resultado: list[Notificacao] = []
        for item in self._itens:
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

    def total(self) -> int:
        return len(self._itens)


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
        self._historico.registrar(notificacao)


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
