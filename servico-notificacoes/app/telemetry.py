"""Módulo de observabilidade e correlação distribuída (ADR-006 — UUID tracking).

Restaura `correlation_id` e `request_id` recebidos nas mensagens SQS (envelope
JSON e `MessageAttributes`) e em requisições HTTP de diagnóstico, mantendo o
formato unificado de logs `[corr=<uuid> req=<uuid>]` adotado nos demais serviços.
"""

from __future__ import annotations

import logging
import socket
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

from starlette.types import ASGIApp, Message, Receive, Scope, Send

LOG_FORMAT = "%(levelname)s | %(name)s | [corr=%(correlation_id)s req=%(request_id)s] | %(message)s"

_correlation_id_ctx: ContextVar[str | None] = ContextVar("correlation_id", default=None)
_request_id_ctx: ContextVar[str | None] = ContextVar("request_id", default=None)


def validar_uuid(valor: str | None) -> str | None:
    """Valida se o valor recebido é um UUID válido; retorna em minúsculas ou None."""
    if not valor:
        return None
    try:
        return str(uuid.UUID(str(valor).strip()))
    except (ValueError, AttributeError, TypeError):
        return None


def validar_ou_gerar_uuid(valor: str | None = None) -> str:
    """Valida o UUID fornecido ou gera um novo UUIDv4 se for nulo ou inválido."""
    valido = validar_uuid(valor)
    return valido if valido is not None else str(uuid.uuid4())


def get_correlation_id() -> str | None:
    return _correlation_id_ctx.get()


def get_request_id() -> str | None:
    return _request_id_ctx.get()


def get_instance_id() -> str:
    """Retorna o identificador da instância/container atual (`socket.gethostname()`)."""
    return socket.gethostname()


@contextmanager
def correlation_scope(
    correlation_id: str | None = None,
    request_id: str | None = None,
) -> Iterator[tuple[str, str]]:
    """Delimita o escopo de rastreabilidade de um evento SQS ou requisição HTTP."""
    corr_id = validar_ou_gerar_uuid(correlation_id)
    req_id = validar_ou_gerar_uuid(request_id)
    tok_corr = _correlation_id_ctx.set(corr_id)
    tok_req = _request_id_ctx.set(req_id)
    try:
        yield corr_id, req_id
    finally:
        _correlation_id_ctx.reset(tok_corr)
        _request_id_ctx.reset(tok_req)


class CorrelationLogFilter(logging.Filter):
    """Injeta `correlation_id` e `request_id` em todos os LogRecords formatados."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.correlation_id = get_correlation_id() or "-"
        record.request_id = get_request_id() or "-"
        return True


def configurar_logging(level: str | int = logging.INFO) -> None:
    """Configura o logger raiz com formatação uniforme e filtro de correlação."""
    if isinstance(level, str):
        level = getattr(logging, level.upper(), logging.INFO)

    root_logger = logging.getLogger()
    root_logger.setLevel(level)

    if not any(isinstance(f, CorrelationLogFilter) for f in root_logger.filters):
        root_logger.addFilter(CorrelationLogFilter())

    if not root_logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter(LOG_FORMAT))
        handler.addFilter(CorrelationLogFilter())
        root_logger.addHandler(handler)
    else:
        for handler in root_logger.handlers:
            handler.setFormatter(logging.Formatter(LOG_FORMAT))
            if not any(isinstance(f, CorrelationLogFilter) for f in handler.filters):
                handler.addFilter(CorrelationLogFilter())


class CorrelationMiddleware:
    """Middleware ASGI para captura, validação e propagação de correlação HTTP."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        headers = dict(scope.get("headers", []))
        raw_corr = headers.get(b"x-correlation-id") or headers.get(b"x-request-id")
        corr_header = raw_corr.decode("latin1") if raw_corr else None
        raw_req = headers.get(b"x-request-id")
        req_header = raw_req.decode("latin1") if raw_req else None

        corr_id = validar_ou_gerar_uuid(corr_header)
        req_id = validar_ou_gerar_uuid(req_header)

        with correlation_scope(correlation_id=corr_id, request_id=req_id):

            async def send_wrapper(message: Message) -> None:
                if message["type"] == "http.response.start":
                    headers_list = list(message.get("headers", []))
                    headers_list.append((b"x-correlation-id", corr_id.encode("latin1")))
                    headers_list.append((b"x-request-id", req_id.encode("latin1")))
                    headers_list.append((b"x-instance-id", get_instance_id().encode("latin1")))
                    message["headers"] = headers_list
                await send(message)

            await self.app(scope, receive, send_wrapper)
