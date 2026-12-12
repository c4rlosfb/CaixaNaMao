"""Entrypoint FastAPI + Worker SQS — servico-notificacoes (ADR-005 / Issue #19)."""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Annotated, Any

import redis.asyncio as aioredis
from fastapi import FastAPI, Query

from app.channels import (
    HistoricoNotificacoes,
    NotificationChannel,
    StructuredLogChannel,
    WebhookChannel,
)
from app.config import settings
from app.idempotency import IdempotencyStore, RedisIdempotencyStore
from app.processor import EventProcessor, MetricasServico
from app.schemas import NotificacoesListResponse, SeveridadeNotificacao, TipoNotificacao
from app.sqs_consumer import Boto3SQSAdapter, SQSConsumerWorker
from app.telemetry import CorrelationMiddleware, configurar_logging, get_instance_id

configurar_logging(settings.log_level)
logger = logging.getLogger(__name__)


class RuntimeNotificacoes:
    """Agrupa dependências vivas do serviço para facilitar injeção e testes."""

    def __init__(
        self,
        *,
        historico: HistoricoNotificacoes,
        idempotency: IdempotencyStore,
        processor: EventProcessor,
        worker: SQSConsumerWorker | None,
    ) -> None:
        self.historico = historico
        self.idempotency = idempotency
        self.processor = processor
        self.worker = worker


def criar_runtime_padrao() -> RuntimeNotificacoes:
    redis_client = aioredis.from_url(settings.redis_url, decode_responses=True)
    historico = HistoricoNotificacoes(
        max_itens=settings.historico_max_itens,
        redis_client=redis_client,
    )
    idempotency: IdempotencyStore = RedisIdempotencyStore(
        redis_client,
        fallback_max_items=settings.idempotency_memory_max_items,
    )

    canais: list[NotificationChannel] = [StructuredLogChannel(historico)]
    if settings.webhook_notificacoes_url:
        canais.append(
            WebhookChannel(
                settings.webhook_notificacoes_url,
                timeout_segundos=settings.webhook_timeout_segundos,
            )
        )

    metricas = MetricasServico()
    processor = EventProcessor(
        idempotency=idempotency,
        channels=canais,
        limiar_estoque_baixo=settings.limiar_estoque_baixo,
        idempotency_processing_ttl_segundos=settings.idempotency_processing_ttl_segundos,
        idempotency_ttl_segundos=settings.idempotency_ttl_segundos,
        metricas=metricas,
    )

    worker: SQSConsumerWorker | None = None
    if settings.worker_habilitado:
        adapter = Boto3SQSAdapter(
            region_name=settings.aws_default_region,
            endpoint_url=settings.aws_endpoint_url,
            aws_access_key_id=settings.aws_access_key_id,
            aws_secret_access_key=settings.aws_secret_access_key,
            aws_session_token=settings.aws_session_token,
            wait_time_seconds=settings.sqs_wait_time_seconds,
            auto_create_queues=settings.sqs_auto_create_queues,
        )
        worker = SQSConsumerWorker(
            adapter=adapter,
            processor=processor,
            queues=[settings.sqs_queue_pedidos, settings.sqs_queue_estoque],
            max_messages=settings.sqs_max_messages,
            wait_time_seconds=settings.sqs_wait_time_seconds,
            visibility_timeout=settings.sqs_visibility_timeout,
            backoff_inicial_segundos=settings.sqs_backoff_inicial_segundos,
            backoff_max_segundos=settings.sqs_backoff_max_segundos,
        )

    return RuntimeNotificacoes(
        historico=historico,
        idempotency=idempotency,
        processor=processor,
        worker=worker,
    )


def criar_app(runtime: RuntimeNotificacoes | None = None) -> FastAPI:
    """Fábrica da aplicação FastAPI com lifespan gerenciando worker SQS e Redis."""

    @asynccontextmanager
    async def lifespan(aplicacao: FastAPI) -> AsyncGenerator[None, None]:
        rt = runtime or criar_runtime_padrao()
        aplicacao.state.runtime = rt
        logger.info("Iniciando servico-notificacoes...")
        if rt.worker is not None:
            await rt.worker.iniciar()
        try:
            yield
        finally:
            logger.info("Encerrando servico-notificacoes...")
            if rt.worker is not None:
                await rt.worker.parar()
            await rt.idempotency.close()

    aplicacao = FastAPI(
        title="CaixaNaMão — Serviço de Notificações (SQS)",
        description=(
            "Consumidor assíncrono das filas AWS SQS (`caixanamao-pedidos-criados` e "
            "`caixanamao-estoque-atualizado`), com idempotência por `event_id`, "
            "alertas de estoque baixo/esgotado e correlação distribuída (ADR-005/ADR-006)."
        ),
        version="0.1.0",
        docs_url="/docs",
        redoc_url="/redoc",
        lifespan=lifespan,
    )
    aplicacao.add_middleware(CorrelationMiddleware)

    def _runtime() -> RuntimeNotificacoes:
        if not hasattr(aplicacao.state, "runtime"):
            aplicacao.state.runtime = runtime or criar_runtime_padrao()
        return aplicacao.state.runtime

    @aplicacao.get("/health", tags=["observabilidade"], summary="Health check do serviço e filas")
    async def health() -> dict[str, Any]:
        rt = _runtime()
        redis_ok = await rt.idempotency.ping()
        filas = rt.worker.status_filas() if rt.worker is not None else {}
        worker_ativo = rt.worker.ativo if rt.worker is not None else False
        todas_conectadas = bool(filas) and all(f["conectada"] for f in filas.values())
        status_geral = "ok" if (not rt.worker or (worker_ativo and todas_conectadas)) else "degraded"
        return {
            "status": status_geral,
            "service": "servico-notificacoes",
            "instance_id": get_instance_id(),
            "worker_ativo": worker_ativo,
            "redis_disponivel": redis_ok,
            "filas": filas,
        }

    @aplicacao.get(
        "/metricas",
        tags=["observabilidade"],
        summary="Contadores operacionais de consumo SQS por fila",
    )
    async def metricas() -> dict[str, Any]:
        rt = _runtime()
        resumo = rt.processor.metricas.resumo()
        resumo["historico_em_memoria"] = rt.historico.total()
        resumo["historico_total"] = await rt.historico.total_async()
        return resumo

    @aplicacao.get(
        "/notificacoes",
        response_model=NotificacoesListResponse,
        tags=["notificacoes"],
        summary="Lista as notificações recentes processadas das filas SQS",
    )
    async def listar_notificacoes(
        tipo: Annotated[TipoNotificacao | None, Query()] = None,
        severidade: Annotated[SeveridadeNotificacao | None, Query()] = None,
        correlation_id: Annotated[str | None, Query()] = None,
        limit: Annotated[int, Query(ge=1, le=200)] = 50,
    ) -> NotificacoesListResponse:
        rt = _runtime()
        itens = await rt.historico.listar_async(
            tipo=tipo,
            severidade=severidade,
            correlation_id=correlation_id,
            limit=limit,
        )
        return NotificacoesListResponse(total=len(itens), itens=itens)

    return aplicacao


app = criar_app()
