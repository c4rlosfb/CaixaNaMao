"""Router de produtos — consulta de catálogo multi-tenant e saldos de estoque via gRPC."""

from __future__ import annotations

import asyncio
import logging
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from typing import Annotated

import jwt
from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.auth.jwt import TokenPayload
from app.clients.estoque_client import EstoqueClient, get_estoque_client
from app.config import settings
from app.dependencies import get_optional_user
from app.schemas.produto import (
    CATALOGO_PRODUTOS_MAP,
    ProdutoResponse,
    listar_catalogo_por_barraca,
)
from app.tenancy import BARRACA_01_ID, BARRACA_02_ID, BARRACA_PADRAO_ID

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/produtos", tags=["produtos"])

EstoqueDep = Annotated[EstoqueClient, Depends(get_estoque_client)]
UsuarioOpcionalDep = Annotated[TokenPayload | None, Depends(get_optional_user)]


@router.get(
    "/dev-tokens",
    include_in_schema=False,
    summary="Retorna tokens JWT pré-configurados para a demonstração",
)
async def get_dev_tokens() -> dict[str, str]:
    """Gera tokens JWT HS256 válidos com o segredo configurado no serviço (apenas dev/demo)."""
    if not settings.permitir_dev_tokens:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Endpoint de tokens de demonstração desabilitado neste ambiente",
        )
    now = datetime.now(timezone.utc)
    exp = now + timedelta(days=365)
    carlos_id = "11111111-0000-0000-0000-000000000001"
    luan_id = "22222222-0000-0000-0000-000000000002"
    token_carlos = jwt.encode(
        {
            "sub": carlos_id,
            "nome": "Carlos",
            "role": "BARRACA",
            "barraca_id": str(BARRACA_01_ID),
            "exp": exp,
        },
        settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
    )
    token_luan = jwt.encode(
        {
            "sub": luan_id,
            "nome": "Luan / Eduardo",
            "role": "BARRACA",
            "barraca_id": str(BARRACA_02_ID),
            "exp": exp,
        },
        settings.jwt_secret,
        algorithm=settings.jwt_algorithm,
    )
    return {
        "vendedor_a": token_carlos,
        "vendedor_b": token_luan,
        "vendedor_a_id": carlos_id,
        "vendedor_b_id": luan_id,
    }


@router.get(
    "",
    response_model=list[ProdutoResponse],
    summary="Lista os produtos do catálogo com saldo atual de estoque",
    description=(
        "Retorna os produtos do catálogo filtrados estritamente pelo `barraca_id` "
        "presente no JWT autenticado (ou todos/por filtro para `ADMIN`), consultando "
        "o saldo atual via gRPC no servico-estoque. Acesso sem token é recusado (401), "
        "exceto quando `PERMITIR_CATALOGO_PUBLICO_DEMO=true`."
    ),
)
async def listar_produtos(
    estoque: EstoqueDep,
    current_user: UsuarioOpcionalDep = None,
    barraca_id: Annotated[
        uuid.UUID | None,
        Query(description="Filtro opcional de barraca (apenas para role ADMIN)"),
    ] = None,
) -> list[ProdutoResponse]:
    """Retorna os produtos do tenant com os saldos atualizados de estoque em tempo real."""
    if current_user is None:
        if not settings.permitir_catalogo_publico_demo:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Autenticação necessária",
                headers={"WWW-Authenticate": "Bearer"},
            )
        tenant_id: uuid.UUID | None = BARRACA_PADRAO_ID
    elif current_user.is_admin:
        tenant_id = barraca_id
    else:
        # Usuário BARRACA nunca pode enxergar catálogo de outra barraca.
        tenant_id = current_user.barraca_id

    itens_catalogo = listar_catalogo_por_barraca(tenant_id)

    async def _montar_produto(base: dict) -> ProdutoResponse:
        resumo = await estoque.consultar_item(base["id"], barraca_id=base["barraca_id"])
        qtd_disponivel = resumo.quantidade_disponivel if resumo is not None else 0
        qtd_reservada = resumo.quantidade_reservada if resumo is not None else 0
        return ProdutoResponse(
            id=base["id"],
            barraca_id=base["barraca_id"],
            nome=base["nome"],
            descricao=base["descricao"],
            preco=base["preco"],
            quantidade_disponivel=qtd_disponivel,
            quantidade_reservada=qtd_reservada,
            estoque_disponivel=resumo is not None,
        )

    produtos = await asyncio.gather(*[_montar_produto(p) for p in itens_catalogo])
    return list(produtos)


@router.get(
    "/{produto_id}",
    response_model=ProdutoResponse,
    summary="Consulta os detalhes e saldo de um produto específico",
)
async def get_produto(
    produto_id: uuid.UUID,
    estoque: EstoqueDep,
    current_user: UsuarioOpcionalDep = None,
) -> ProdutoResponse:
    """Busca um produto no catálogo e seu saldo atual no estoque."""
    if current_user is None and not settings.permitir_catalogo_publico_demo:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Autenticação necessária",
            headers={"WWW-Authenticate": "Bearer"},
        )

    base = CATALOGO_PRODUTOS_MAP.get(produto_id)
    if not base:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Produto {produto_id} não encontrado no catálogo",
        )

    tenant_esperado = (
        BARRACA_PADRAO_ID
        if current_user is None
        else (None if current_user.is_admin else current_user.barraca_id)
    )
    if tenant_esperado is not None and base["barraca_id"] != tenant_esperado:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Produto {produto_id} não encontrado no catálogo",
        )

    resumo = await estoque.consultar_item(produto_id, barraca_id=base["barraca_id"])
    qtd_disponivel = resumo.quantidade_disponivel if resumo is not None else 0
    qtd_reservada = resumo.quantidade_reservada if resumo is not None else 0

    return ProdutoResponse(
        id=base["id"],
        barraca_id=base["barraca_id"],
        nome=base["nome"],
        descricao=base["descricao"],
        preco=base["preco"],
        quantidade_disponivel=qtd_disponivel,
        quantidade_reservada=qtd_reservada,
        estoque_disponivel=resumo is not None,
    )


@router.post(
    "/reestocar",
    include_in_schema=False,
    summary="Aciona o reestoque dos itens para demonstração",
)
async def reestocar_produtos() -> dict[str, str]:
    """Chama o servico-estoque para reexecutar o seed de demonstração (somente demo)."""
    if not settings.permitir_reestoque_demo:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reestoque de demonstração desabilitado neste ambiente",
        )

    url = f"{settings.estoque_http_url.rstrip('/')}/reestocar"
    req = urllib.request.Request(url, data=b"", method="POST")

    def _do_post() -> bytes:
        with urllib.request.urlopen(req, timeout=5.0) as resp:
            return resp.read()

    try:
        await asyncio.to_thread(_do_post)
        return {"status": "ok", "mensagem": "Estoque restaurado com sucesso"}
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        logger.warning("Falha ao acionar reestoque no servico-estoque: %s", exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Falha ao acionar reestoque no serviço de estoque",
        ) from exc
