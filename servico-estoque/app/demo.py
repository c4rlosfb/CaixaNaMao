"""Router legado de demonstração do servico-estoque (HTTP :8002).

A comunicação oficial entre `servico-pedidos` e `servico-estoque` para reestoque
ocorre exclusivamente via RPC gRPC `EstoqueService.Reestocar` (`:50051` — issue #91).
Esta rota HTTP permanece apenas como compatibilidade legada para scripts locais de
demonstração quando `PERMITIR_REESTOQUE_DEMO=true`; em produção/homologação
(`PERMITIR_REESTOQUE_DEMO=false`), a porta `:8002` expõe apenas `/health` e `/health/ready`.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Response, status
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.config import settings
from app.demo_seed import executar_reestoque_demo

logger = logging.getLogger(__name__)


def criar_router_demo(
    *,
    session_factory: async_sessionmaker[AsyncSession],
) -> APIRouter:
    """Cria rotas legadas de demonstração (montadas apenas com `PERMITIR_REESTOQUE_DEMO=true`)."""
    router = APIRouter(tags=["demo-legado"])

    @router.post(
        "/reestocar",
        deprecated=True,
        include_in_schema=False,
        summary="[LEGADO] Restaura os saldos padrão para demonstração",
        description=(
            "Endpoint HTTP legado mantido apenas para scripts locais de demonstração "
            "quando `PERMITIR_REESTOQUE_DEMO=true`. Prefira o RPC gRPC `Reestocar`."
        ),
    )
    async def reestocar(response: Response) -> dict[str, str]:
        if not settings.permitir_reestoque_demo:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Reestoque de demonstração desabilitado neste ambiente",
            )

        async with session_factory() as session:
            await executar_reestoque_demo(session)

        response.headers["Deprecation"] = "true"
        logger.info("Reestoque HTTP legado de demonstração executado com sucesso")
        return {"status": "ok", "mensagem": "Estoque restaurado com sucesso"}

    return router
