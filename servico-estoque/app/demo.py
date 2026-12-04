"""Router de demonstração do servico-estoque (separado dos probes de health)."""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, status
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import settings
from app.demo_seed import executar_reestoque_demo

logger = logging.getLogger(__name__)


def criar_router_demo(
    *,
    session_factory: async_sessionmaker[AsyncSession],
) -> APIRouter:
    """Cria rotas exclusivas de demonstração (habilitadas apenas via feature flag)."""
    router = APIRouter(tags=["demo"])

    @router.post(
        "/reestocar",
        summary="Restaura os saldos padrão para demonstração",
        description=(
            "Reset de demonstração (não é auditoria): restaura os 6 itens das duas "
                        "barracas para o estado inicial sem apagar locks ativos no Redis."
        ),
    )
    async def reestocar() -> dict[str, str]:
        if not settings.permitir_reestoque_demo:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Reestoque de demonstração desabilitado neste ambiente",
            )

        async with session_factory() as session:
            await executar_reestoque_demo(session)

        logger.info("Reestoque de demonstração executado com sucesso")
        return {"status": "ok", "mensagem": "Estoque restaurado com sucesso"}

    return router
