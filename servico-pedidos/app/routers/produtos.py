"""Router de produtos — consulta de catálogo multi-tenant e saldos de estoque via gRPC."""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime, timedelta, timezone
from typing import Annotated

import jwt
from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from app.auth.jwt import TokenPayload
from app.clients.estoque_client import EstoqueClient, StatusReestoque, get_estoque_client
from app.clients.loja_client import LojaClient, get_loja_client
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
LojaClientDep = Annotated[LojaClient, Depends(get_loja_client)]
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
    request: Request,
    estoque: EstoqueDep,
    loja_client: LojaClientDep,
    current_user: UsuarioOpcionalDep = None,
    barraca_id: Annotated[
        uuid.UUID | None,
        Query(description="Filtro opcional de barraca (ADMIN ou LOJA para suas barracas)"),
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
        itens_catalogo = listar_catalogo_por_barraca(BARRACA_PADRAO_ID)
    elif current_user.is_admin:
        itens_catalogo = listar_catalogo_por_barraca(barraca_id)
    elif current_user.is_loja:
        auth_header = request.headers.get("authorization", "")
        barracas_loja = await loja_client.listar_barracas_autorizadas(auth_header)
        if barraca_id is not None:
            if barraca_id not in barracas_loja:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Barraca não pertence à sua loja",
                )
            itens_catalogo = listar_catalogo_por_barraca(barraca_id)
        else:
            itens_catalogo = [
                p for p in listar_catalogo_por_barraca(None) if p["barraca_id"] in barracas_loja
            ]
    else:
        # Usuário BARRACA nunca pode enxergar catálogo de outra barraca.
        itens_catalogo = listar_catalogo_por_barraca(current_user.barraca_id)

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
    request: Request,
    estoque: EstoqueDep,
    loja_client: LojaClientDep,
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

    if current_user is not None and current_user.is_loja:
        auth_header = request.headers.get("authorization", "")
        barracas_loja = await loja_client.listar_barracas_autorizadas(auth_header)
        if base["barraca_id"] not in barracas_loja:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Produto pertence a uma barraca fora da sua loja",
            )
    else:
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
    summary="Aciona o reestoque dos itens para demonstração via gRPC",
)
async def reestocar_produtos(estoque: EstoqueDep) -> dict[str, object]:
    """Chama o servico-estoque via gRPC para reexecutar o seed de demonstração (somente demo)."""
    if not settings.permitir_reestoque_demo:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reestoque de demonstração desabilitado neste ambiente",
        )

    resultado = await estoque.reestocar(request_uuid=uuid.uuid4())
    if resultado.sucesso:
        return {
            "status": "ok",
            "mensagem": "Estoque restaurado com sucesso",
            "itens_restaurados": resultado.itens_restaurados,
        }

    if resultado.status == StatusReestoque.DESABILITADO:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Reestoque de demonstração desabilitado no serviço de estoque",
        )
    if resultado.status == StatusReestoque.ESTOQUE_BLOQUEADO:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Estoque em uso por outra operação; tente novamente em instantes",
        )
    if resultado.status == StatusReestoque.INDISPONIVEL:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Serviço de estoque temporariamente indisponível",
            headers={"Retry-After": str(int(settings.circuit_breaker_reset_segundos))},
        )

    logger.warning("Falha ao acionar reestoque via gRPC no servico-estoque: %s", resultado.mensagem)
    raise HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail="Falha ao acionar reestoque no serviço de estoque",
    )
