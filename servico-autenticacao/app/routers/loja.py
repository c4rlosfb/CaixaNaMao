"""Rotas do operador `LOJA` (hierarquia v2 — issue #90).

Todo escopo vem de `loja_id` do usuário autenticado (carregado do banco), nunca
de query/body. Uma barraca de outra loja responde **403**, não 404: o chamador
está autenticado, mas o recurso está fora do seu tenant.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auditoria import registrar_auditoria
from app.deps import get_loja, get_sessao
from app.models.entities import Barraca, Usuario
from app.schemas import BarracaCreate, BarracaResponse, BarracaUpdate
from app.security import hash_senha
from app.tokens import credencial_da_barraca, resposta_barraca, revogar_refresh_tokens

router = APIRouter(
    prefix="/auth/loja",
    tags=["loja"],
    dependencies=[Depends(get_loja)],
)

SessaoDep = Annotated[AsyncSession, Depends(get_sessao)]
LojaDep = Annotated[Usuario, Depends(get_loja)]


async def _barraca_da_loja(
    sessao: AsyncSession, barraca_id: uuid.UUID, loja_id: uuid.UUID
) -> Barraca:
    """Carrega a barraca garantindo que ela pertence à loja do operador."""
    barraca = await sessao.get(Barraca, barraca_id)
    if barraca is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Barraca não encontrada",
        )
    if barraca.loja_id != loja_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Barraca pertence a outra loja",
        )
    return barraca


@router.get(
    "/barracas",
    response_model=list[BarracaResponse],
    summary="Lista as barracas da própria loja",
)
async def listar_barracas(sessao: SessaoDep, loja: LojaDep) -> list[BarracaResponse]:
    """Lista barracas e credenciais estritamente da loja do operador."""
    resultado = await sessao.execute(
        select(Barraca, Usuario)
        .outerjoin(Usuario, Usuario.barraca_id == Barraca.id)
        .where(Barraca.loja_id == loja.loja_id)
        .order_by(Barraca.criado_em)
    )

    por_barraca: dict[uuid.UUID, BarracaResponse] = {}
    for barraca, usuario in resultado.all():
        atual = por_barraca.get(barraca.id)
        if atual is None or (
            atual.usuario_ativo is False and usuario is not None and usuario.ativo
        ):
            por_barraca[barraca.id] = resposta_barraca(barraca, usuario)
    return list(por_barraca.values())


@router.post(
    "/barracas",
    response_model=BarracaResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Cria barraca na própria loja",
)
async def criar_barraca(
    dados: BarracaCreate,
    sessao: SessaoDep,
    loja: LojaDep,
    request: Request,
) -> BarracaResponse:
    """Cria a barraca e a credencial compartilhada dentro da própria loja."""
    if dados.loja_id is not None and dados.loja_id != loja.loja_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Operador LOJA só cria barracas na própria loja",
        )

    existente = (
        await sessao.execute(select(Usuario).where(Usuario.login == dados.login))
    ).scalar_one_or_none()
    if existente is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Login já utilizado por outra credencial",
        )

    barraca = Barraca(nome=dados.nome, ativa=True, loja_id=loja.loja_id)
    try:
        sessao.add(barraca)
        await sessao.flush()

        usuario = Usuario(
            nome=dados.nome,
            login=dados.login,
            senha_hash=hash_senha(dados.senha),
            role="BARRACA",
            barraca_id=barraca.id,
            oauth_provider="local",
            ativo=True,
        )
        sessao.add(usuario)
        await sessao.flush()
    except IntegrityError as exc:
        # Corrida check-then-insert entre réplicas: o login único decide.
        await sessao.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Login já utilizado por outra credencial",
        ) from exc

    await registrar_auditoria(
        sessao,
        acao="BARRACA_CRIADA",
        usuario=loja,
        barraca_id=barraca.id,
        loja_id=loja.loja_id,
        recurso_tipo="barraca",
        recurso_id=str(barraca.id),
        detalhes={"nome": barraca.nome, "login": usuario.login},
        request=request,
    )
    return resposta_barraca(barraca, usuario)


@router.patch(
    "/barracas/{barraca_id}",
    response_model=BarracaResponse,
    summary="Atualiza nome/status de uma barraca da própria loja",
)
async def atualizar_barraca(
    barraca_id: uuid.UUID,
    dados: BarracaUpdate,
    sessao: SessaoDep,
    loja: LojaDep,
    request: Request,
) -> BarracaResponse:
    """Atualiza a barraca; desativada, revoga os refresh tokens da credencial."""
    if dados.nome is None and dados.ativa is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Informe ao menos um campo para atualizar (nome ou ativa)",
        )

    barraca = await _barraca_da_loja(sessao, barraca_id, loja.loja_id)
    usuario = await credencial_da_barraca(sessao, barraca.id)

    if dados.nome is not None:
        barraca.nome = dados.nome
    if dados.ativa is not None:
        barraca.ativa = dados.ativa
        if not dados.ativa:
            await revogar_refresh_tokens(sessao, usuario.id)

    await sessao.flush()
    await registrar_auditoria(
        sessao,
        acao="BARRACA_ATUALIZADA",
        usuario=loja,
        barraca_id=barraca.id,
        loja_id=loja.loja_id,
        recurso_tipo="barraca",
        recurso_id=str(barraca.id),
        detalhes={"nome": barraca.nome, "ativa": barraca.ativa, "login": usuario.login},
        request=request,
    )
    return resposta_barraca(barraca, usuario)
