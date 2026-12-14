"""Entrypoint da aplicação FastAPI — servico-pedidos."""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from app.clients.audit_client import AuditClient, get_audit_client
from app.clients.circuit_breaker import CircuitBreaker
from app.clients.estoque_client import EstoqueClient, get_estoque_client
from app.clients.loja_client import get_loja_client
from app.config import settings
from app.db import dispose_engine
from app.routers import admin, cotas, pedidos, produtos
from app.services.comando_pedidos_worker import (
    ComandoPedidosWorker,
    ambiente_sqs_disponivel,
    get_comando_pedidos_worker,
)
from app.services.pedido_eventos import get_pedido_event_bus
from app.services.pedido_service import aguardar_publicacoes
from app.telemetry import CorrelationMiddleware, configurar_logging, get_instance_id

configurar_logging()
logger = logging.getLogger(__name__)



@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Inicializa e encerra recursos compartilhados (canal gRPC, auditoria, pool do banco)."""
    logger.info("Iniciando servico-pedidos...")
    client: EstoqueClient = get_estoque_client()
    audit: AuditClient = get_audit_client()
    worker: ComandoPedidosWorker = get_comando_pedidos_worker()
    if not getattr(audit, "sqs_configurado", False) and not settings.internal_audit_token.strip():
        logger.warning(
            "Auditoria SQS e INTERNAL_AUDIT_TOKEN não configurados: eventos de auditoria em "
            "servico-pedidos não serão emitidos (configure AWS SQS ou INTERNAL_AUDIT_TOKEN)."
        )
    if settings.sqs_comandos_worker_habilitado and ambiente_sqs_disponivel():
        await worker.iniciar()
    try:
        yield
    finally:
        logger.info("Encerrando servico-pedidos...")
        if worker.ativo:
            await worker.parar()
        await aguardar_publicacoes()
        await get_pedido_event_bus().close()
        await get_loja_client().close()
        await audit.close()
        await client.close()
        # Fecha o pool do SQLAlchemy (sem isso as conexões ficam até o processo morrer).
        await dispose_engine()


app = FastAPI(
    title="CaixaNaMão — Serviço de Pedidos",
    description=(
        "Responsável pela criação, consulta e cancelamento de pedidos. "
        "Coordena reserva de estoque via gRPC e publica eventos no SQS."
    ),
    version="0.1.0",
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
)

CORS_METHODS = ["GET", "POST", "PATCH", "OPTIONS"]
CORS_HEADERS = [
    "Authorization",
    "Content-Type",
    "Idempotency-Key",
    "X-Correlation-ID",
    "X-Request-ID",
    "X-Terminal-ID",
]
CORS_EXPOSE_HEADERS = ["X-Correlation-ID", "X-Request-ID", "X-Instance-ID"]


def aplicar_cors(aplicacao: FastAPI, allow_origins: list[str] | None = None) -> None:
    """Aplica o middleware CORS com a configuração padrão do servico-pedidos."""
    aplicacao.add_middleware(
        CORSMiddleware,
        allow_origins=allow_origins if allow_origins is not None else settings.cors_origins_list,
        allow_methods=CORS_METHODS,
        allow_headers=CORS_HEADERS,
        expose_headers=CORS_EXPOSE_HEADERS,
    )


app.add_middleware(CorrelationMiddleware)
aplicar_cors(app)

app.include_router(pedidos.router)
app.include_router(produtos.router)
app.include_router(cotas.router)
app.include_router(admin.router)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", include_in_schema=False, response_model=None)
async def root():
    index_path = STATIC_DIR / "index.html"
    if index_path.exists():
        return FileResponse(index_path, media_type="text/html")
    return {"message": "CaixaNaMão — Serviço de Pedidos"}



@app.get("/health", tags=["health"], summary="Health check")
async def health() -> dict[str, object]:
    override = app.dependency_overrides.get(get_estoque_client)
    estoque = override() if override is not None else get_estoque_client()
    circuito = getattr(estoque, "circuito", None)
    if not isinstance(circuito, CircuitBreaker):
        circuito = get_estoque_client().circuito
    return {
        "status": "ok",
        "service": "servico-pedidos",
        "instance_id": get_instance_id(),
        "circuit_breaker": {
            "estado": circuito.estado.value,
            "falhas_consecutivas": circuito.falhas_consecutivas,
        },
        "sqs_comandos_worker": get_comando_pedidos_worker().status(),
    }

