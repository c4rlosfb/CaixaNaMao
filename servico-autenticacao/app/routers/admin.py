"""Rotas do Login Mestre (`ADMIN`): gestão de barracas e credenciais."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auditoria import registrar_auditoria
from app.deps import get_admin, get_sessao
from app.models.entities import Barraca, RefreshToken, Usuario
from app.schemas import (
    BarracaCreate,
    BarracaResponse,
    BarracaStatusUpdate,
    MensagemResponse,
    ResetSenhaRequest,
)
from app.security import hash_senha

router = APIRouter(
    prefix="/auth/admin",
    tags=["admin"],
    dependencies=[Depends(get_admin)],
)

SessaoDep = Annotated[AsyncSession, Depends(get_sessao)]
AdminDep = Annotated[Usuario, Depends(get_admin)]


def _resposta(barraca: Barraca, usuario: Usuario | None) -> BarracaResponse:
    return BarracaResponse(
        id=barraca.id,
        nome=barraca.nome,
        ativa=barraca.ativa,
        criado_em=barraca.criado_em,
        login=usuario.login if usuario else None,
        usuario_id=usuario.id if usuario else None,
        usuario_ativo=usuario.ativo if usuario else None,
    )


async def _revogar_refresh_tokens(sessao: AsyncSession, usuario_id: uuid.UUID) -> None:
    """Revoga todos os refresh tokens válidos de um usuário (bloqueio/reset)."""
    await sessao.execute(
        update(RefreshToken)
        .where(RefreshToken.usuario_id == usuario_id, RefreshToken.revogado.is_(False))
        .values(revogado=True)
    )


async def _barraca_ou_404(sessao: AsyncSession, barraca_id: uuid.UUID) -> Barraca:
    barraca = await sessao.get(Barraca, barraca_id)
    if barraca is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Barraca não encontrada",
        )
    return barraca


async def _credencial_da_barraca(sessao: AsyncSession, barraca_id: uuid.UUID) -> Usuario:
    usuario = (
        await sessao.execute(
            select(Usuario).where(Usuario.barraca_id == barraca_id, Usuario.role == "BARRACA")
        )
    ).scalars().first()
    if usuario is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Barraca sem credencial de acesso",
        )
    return usuario


@router.post(
    "/barracas",
    response_model=BarracaResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Cria barraca + credencial compartilhada",
)
async def criar_barraca(
    dados: BarracaCreate,
    sessao: SessaoDep,
    admin: AdminDep,
    request: Request,
) -> BarracaResponse:
    """Cria o tenant e o login compartilhado da barraca (somente ADMIN)."""
    existente = (
        await sessao.execute(select(Usuario).where(Usuario.login == dados.login))
    ).scalar_one_or_none()
    if existente is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Login já utilizado por outra credencial",
        )

    barraca = Barraca(nome=dados.nome, ativa=True)
    sessao.add(barraca)
    await sessao.flush()

    usuario = Usuario(
        nome=dados.nome,
        login=dados.login,
        senha_hash=hash_senha(dados.senha),
        role="BARRACA",
        barraca_id=barraca.id,
        ativo=True,
    )
    sessao.add(usuario)
    await sessao.flush()

    await registrar_auditoria(
        sessao,
        acao="BARRACA_CRIADA",
        usuario=admin,
        barraca_id=barraca.id,
        recurso_tipo="barraca",
        recurso_id=str(barraca.id),
        detalhes={"nome": barraca.nome, "login": usuario.login},
        request=request,
    )

    return _resposta(barraca, usuario)


@router.get("/barracas", response_model=list[BarracaResponse], summary="Lista barracas")
async def listar_barracas(sessao: SessaoDep) -> list[BarracaResponse]:
    """Lista todas as barracas com status e login da credencial.

    A listagem é por barraca: se houver mais de uma credencial para o mesmo
    tenant (ex.: uma desativada ao lado da ativa), a resposta traz uma linha
    só, priorizando a credencial ativa.
    """
    resultado = await sessao.execute(
        select(Barraca, Usuario)
        .outerjoin(Usuario, Usuario.barraca_id == Barraca.id)
        .order_by(Barraca.criado_em)
    )

    por_barraca: dict[uuid.UUID, BarracaResponse] = {}
    for barraca, usuario in resultado.all():
        atual = por_barraca.get(barraca.id)
        if atual is None or (
            atual.usuario_ativo is False and usuario is not None and usuario.ativo
        ):
            por_barraca[barraca.id] = _resposta(barraca, usuario)

    return list(por_barraca.values())


@router.patch(
    "/barracas/{barraca_id}/status",
    response_model=BarracaResponse,
    summary="Ativa/desativa o acesso da barraca",
)
async def alterar_status(
    barraca_id: uuid.UUID,
    dados: BarracaStatusUpdate,
    sessao: SessaoDep,
    admin: AdminDep,
    request: Request,
) -> BarracaResponse:
    """Ativa ou desativa o acesso; ao desativar, revoga os refresh tokens."""
    barraca = await _barraca_ou_404(sessao, barraca_id)
    usuario = await _credencial_da_barraca(sessao, barraca_id)

    barraca.ativa = dados.ativa
    if not dados.ativa:
        await _revogar_refresh_tokens(sessao, usuario.id)

    await sessao.flush()
    await registrar_auditoria(
        sessao,
        acao="BARRACA_STATUS_ALTERADO",
        usuario=admin,
        barraca_id=barraca.id,
        recurso_tipo="barraca",
        recurso_id=str(barraca.id),
        detalhes={"ativa": dados.ativa, "login": usuario.login},
        request=request,
    )
    return _resposta(barraca, usuario)


@router.post(
    "/barracas/{barraca_id}/reset-senha",
    response_model=MensagemResponse,
    summary="Redefine a senha da credencial da barraca",
)
async def resetar_senha(
    barraca_id: uuid.UUID,
    dados: ResetSenhaRequest,
    sessao: SessaoDep,
    admin: AdminDep,
    request: Request,
) -> MensagemResponse:
    """Troca o hash da credencial e revoga os refresh tokens existentes."""
    barraca = await _barraca_ou_404(sessao, barraca_id)
    usuario = await _credencial_da_barraca(sessao, barraca_id)

    usuario.senha_hash = hash_senha(dados.senha_nova)
    await _revogar_refresh_tokens(sessao, usuario.id)
    await sessao.flush()
    await registrar_auditoria(
        sessao,
        acao="BARRACA_SENHA_RESETADA",
        usuario=admin,
        barraca_id=barraca.id,
        recurso_tipo="barraca",
        recurso_id=str(barraca.id),
        detalhes={"login": usuario.login},
        request=request,
    )

    return MensagemResponse(mensagem=f"Senha da credencial da {barraca.nome} redefinida")
