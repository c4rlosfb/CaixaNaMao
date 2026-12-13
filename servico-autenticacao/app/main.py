"""Entrypoint da aplicação FastAPI — servico-autenticacao."""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.config import settings
from app.db import dispose_engine
from app.routers import admin, audit, auth, loja, oauth
from app.services.auditoria_worker import (
    ambiente_sqs_disponivel,
    get_auditoria_worker,
)
from app.telemetry import CorrelationMiddleware, configurar_logging, get_instance_id

configurar_logging(settings.log_level)
logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Inicializa e encerra os recursos compartilhados (banco e consumidor SQS)."""
    logger.info("Iniciando servico-autenticacao...")
    auditoria_worker = get_auditoria_worker()
    worker_iniciado = False
    if settings.sqs_auditoria_worker_habilitado and ambiente_sqs_disponivel():
        try:
            await auditoria_worker.iniciar()
            worker_iniciado = True
        except Exception:  # noqa: BLE001 - SQS indisponível não derruba a autenticação
            logger.exception("Falha ao iniciar o consumidor SQS de auditoria")
    else:
        logger.info(
            "Consumidor SQS de auditoria desabilitado (sem AWS_ENDPOINT_URL/credenciais)"
        )
    try:
        yield
    finally:
        if worker_iniciado:
            await auditoria_worker.parar()
        logger.info("Encerrando servico-autenticacao...")
        await dispose_engine()


app = FastAPI(
    title="CaixaNaMão — Serviço de Autenticação",
    description=(
        "Autenticação com JWT (RBAC ADMIN/LOJA/BARRACA), OAuth 2.0 com PKCE, "
        "multi-tenancy por loja/barraca e trilha de auditoria append-only."
    ),
    version="0.1.0",
    docs_url="/docs",
    redoc_url="/redoc",
    lifespan=lifespan,
)

app.add_middleware(CorrelationMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.cors_origins_list,
    allow_methods=["GET", "POST", "PATCH", "OPTIONS"],
    allow_headers=[
        "Authorization",
        "Content-Type",
        "Idempotency-Key",
        "X-Correlation-ID",
        "X-Request-ID",
        "X-Terminal-ID",
    ],
    expose_headers=["X-Correlation-ID", "X-Request-ID", "X-Instance-ID"],
)

app.include_router(auth.router)
app.include_router(oauth.router)
app.include_router(admin.router)
app.include_router(loja.router)
app.include_router(audit.router)


@app.get("/health", tags=["health"], summary="Health check")
async def health() -> dict[str, object]:
    try:
        status_auditoria = get_auditoria_worker().status()
    except Exception as exc:  # noqa: BLE001 - health não pode falhar por SQS
        status_auditoria = {"ativo": False, "erro": str(exc)}
    return {
        "status": "ok",
        "service": "servico-autenticacao",
        "instance_id": get_instance_id(),
        "auditoria_sqs": status_auditoria,
    }
