"""Módulo de observabilidade, correlação distribuída e identidade do ator — servico-estoque.

Referência: docs/arquitetura.md, ADR-006 e Issue #63.

Padroniza o rastreio de transações ponta a ponta:
- Interceptador gRPC para capturar e propagar `x-correlation-id`, `x-request-id`
  e a identidade do operador OAuth (`x-actor-id`, `x-actor-email`, `x-oauth-provider`);
- Propagação via contexto assíncrono (`contextvars`);
- Middleware ASGI para o serviço de health check HTTP (porta 8002);
- Filtro de log para formato unificado com `[corr=<uuid> req=<uuid> actor=<ator>]`.
"""

from __future__ import annotations

import logging
import socket
import uuid
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

import grpc
import grpc.aio
from starlette.types import ASGIApp, Message, Receive, Scope, Send

CORRELATION_ID_HEADER = "x-correlation-id"
REQUEST_ID_HEADER = "x-request-id"
INSTANCE_ID_HEADER = "x-instance-id"
CORRELATION_ID_HTTP_HEADER = "X-Correlation-ID"
REQUEST_ID_HTTP_HEADER = "X-Request-ID"
INSTANCE_ID_HTTP_HEADER = "X-Instance-ID"

ACTOR_ID_HEADER = "x-actor-id"
ACTOR_EMAIL_HEADER = "x-actor-email"
OAUTH_PROVIDER_HEADER = "x-oauth-provider"

LOG_FORMAT = (
    "%(levelname)s | %(name)s | [corr=%(correlation_id)s req=%(request_id)s actor=%(actor)s] "
    "| %(message)s"
)

_correlation_id_ctx: ContextVar[str | None] = ContextVar("correlation_id", default=None)
_request_id_ctx: ContextVar[str | None] = ContextVar("request_id", default=None)
_actor_id_ctx: ContextVar[str | None] = ContextVar("actor_id", default=None)
_actor_email_ctx: ContextVar[str | None] = ContextVar("actor_email", default=None)
_oauth_provider_ctx: ContextVar[str | None] = ContextVar("oauth_provider", default=None)


def validar_uuid(valor: str | None) -> str | None:
    """Valida se o valor recebido é um UUID válido; retorna a representação canônica em minúsculas ou None."""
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
    """Retorna o correlation_id do contexto assíncrono atual."""
    return _correlation_id_ctx.get()


def get_instance_id() -> str:
    """Retorna o identificador da instância/container atual (`socket.gethostname()`)."""
    return socket.gethostname()


def get_request_id() -> str | None:
    """Retorna o request_id do contexto assíncrono atual."""
    return _request_id_ctx.get()


def get_actor_id() -> str | None:
    """Retorna o UUID do operador propagado via metadados gRPC."""
    return _actor_id_ctx.get()


def get_actor_email() -> str | None:
    """Retorna o e-mail do operador propagado via metadados gRPC."""
    return _actor_email_ctx.get()


def get_oauth_provider() -> str | None:
    """Retorna o provedor OAuth do operador propagado via metadados gRPC."""
    return _oauth_provider_ctx.get()


@contextmanager
def actor_scope(
    *,
    actor_id: str | None = None,
    actor_email: str | None = None,
    oauth_provider: str | None = None,
) -> Iterator[None]:
    """Context manager que delimita o ator no contexto assíncrono."""
    tok_id = _actor_id_ctx.set(actor_id)
    tok_email = _actor_email_ctx.set(actor_email)
    tok_prov = _oauth_provider_ctx.set(oauth_provider)
    try:
        yield
    finally:
        _actor_id_ctx.reset(tok_id)
        _actor_email_ctx.reset(tok_email)
        _oauth_provider_ctx.reset(tok_prov)


@contextmanager
def correlation_scope(
    correlation_id: str | None = None,
    request_id: str | None = None,
) -> Iterator[tuple[str, str]]:
    """Context manager para delimitar o escopo de uma transação assíncrona."""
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
    """Injeta `correlation_id`, `request_id` e `actor` em todos os LogRecords."""

    def filter(self, record: logging.LogRecord) -> bool:
        record.correlation_id = get_correlation_id() or "-"
        record.request_id = get_request_id() or "-"
        record.actor = get_actor_email() or get_actor_id() or "-"
        return True


def configurar_logging(level: str | int = logging.INFO) -> None:
    """Configura o logger raiz com formatação uniforme e filtro de correlação."""
    if isinstance(level, str):
        level = getattr(logging, level.upper(), logging.INFO)

    root_logger = logging.getLogger()
    root_logger.setLevel(level)

    filtro_presente = any(isinstance(f, CorrelationLogFilter) for f in root_logger.filters)
    if not filtro_presente:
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
    """Middleware ASGI para captura, validação e propagação de correlação HTTP no health check."""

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

        with correlation_scope(correlation_id=corr_id, request_id=req_id), actor_scope():

            async def send_wrapper(message: Message) -> None:
                if message["type"] == "http.response.start":
                    headers_list = list(message.get("headers", []))
                    headers_list.append((b"x-correlation-id", corr_id.encode("latin1")))
                    headers_list.append((b"x-request-id", req_id.encode("latin1")))
                    headers_list.append((b"x-instance-id", get_instance_id().encode("latin1")))
                    message["headers"] = headers_list
                await send(message)

            await self.app(scope, receive, send_wrapper)


class CorrelationServerInterceptor(grpc.aio.ServerInterceptor):
    """Interceptor gRPC para capturar correlação UUID e identidade do ator OAuth."""

    async def intercept_service(
        self,
        continuation: Callable[[grpc.HandlerCallDetails], Awaitable[grpc.RpcMethodHandler]],
        handler_call_details: grpc.HandlerCallDetails,
    ) -> grpc.RpcMethodHandler:
        handler = await continuation(handler_call_details)
        if handler is None:
            return None

        if handler.unary_unary:
            orig = handler.unary_unary

            async def unary_wrapper(request: Any, context: grpc.aio.ServicerContext) -> Any:
                metadata = dict(context.invocation_metadata() or [])
                corr_id = validar_ou_gerar_uuid(metadata.get(CORRELATION_ID_HEADER))
                req_id = validar_ou_gerar_uuid(metadata.get(REQUEST_ID_HEADER))
                actor_id = validar_uuid(metadata.get(ACTOR_ID_HEADER))
                raw_email = metadata.get(ACTOR_EMAIL_HEADER)
                actor_email = (
                    str(raw_email).strip() if isinstance(raw_email, str) and raw_email.strip() else None
                )
                raw_provider = metadata.get(OAUTH_PROVIDER_HEADER)
                oauth_provider = (
                    str(raw_provider).strip().lower()
                    if isinstance(raw_provider, str) and raw_provider.strip()
                    else None
                )

                with (
                    correlation_scope(correlation_id=corr_id, request_id=req_id),
                    actor_scope(
                        actor_id=actor_id,
                        actor_email=actor_email,
                        oauth_provider=oauth_provider,
                    ),
                ):
                    trailing: list[tuple[str, str]] = [
                        (CORRELATION_ID_HEADER, corr_id),
                        (REQUEST_ID_HEADER, req_id),
                    ]
                    if actor_id:
                        trailing.append((ACTOR_ID_HEADER, actor_id))
                    context.set_trailing_metadata(tuple(trailing))
                    return await orig(request, context)

            return grpc.unary_unary_rpc_method_handler(
                unary_wrapper,
                request_deserializer=handler.request_deserializer,
                response_serializer=handler.response_serializer,
            )

        return handler
