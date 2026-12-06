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
from app.clients.estoque_client import EstoqueClient, get_estoque_client
from app.config import settings
from app.db import dispose_engine
from app.routers import admin, cotas, pedidos, produtos
from app.telemetry import CorrelationMiddleware, configurar_logging

configurar_logging()
logger = logging.getLogger(__name__)



@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Inicializa e encerra recursos compartilhados (canal gRPC, auditoria, pool do banco)."""
    logger.info("Iniciando servico-pedidos...")
    if not settings.internal_audit_token.strip():
        logger.warning(
            "INTERNAL_AUDIT_TOKEN não configurado: eventos de auditoria em servico-pedidos "
            "não serão enviados ao servico-autenticacao (defina INTERNAL_AUDIT_TOKEN no .env "
            "ou execute scripts/deploy.sh)."
        )
    client: EstoqueClient = get_estoque_client()
    audit: AuditClient = get_audit_client()
    yield
    logger.info("Encerrando servico-pedidos...")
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
CORS_EXPOSE_HEADERS = ["X-Correlation-ID", "X-Request-ID"]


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
async def health() -> dict[str, str]:
    return {"status": "ok", "service": "servico-pedidos"}

