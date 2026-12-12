"""Rotas do Login Mestre (`ADMIN`): lojas, barracas e credenciais."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auditoria import registrar_auditoria
from app.deps import get_admin, get_sessao
from app.models.entities import Barraca, Loja, Usuario
from app.schemas import (
    BarracaCreate,
    BarracaResponse,
    BarracaStatusUpdate,
    LojaCreate,
    LojaResponse,
    LojaUpdate,
    MensagemResponse,
    ResetSenhaRequest,
)
from app.security import hash_senha
from app.tenancy import LOJA_PADRAO_ID
from app.tokens import (
    credencial_da_barraca,
    resposta_barraca,
    revogar_refresh_tokens,
    revogar_refresh_tokens_da_loja,
)

router = APIRouter(
    prefix="/auth/admin",
    tags=["admin"],
    dependencies=[Depends(get_admin)],
)

SessaoDep = Annotated[AsyncSession, Depends(get_sessao)]
AdminDep = Annotated[Usuario, Depends(get_admin)]


async def _barraca_ou_404(sessao: AsyncSession, barraca_id: uuid.UUID) -> Barraca:
    barraca = await sessao.get(Barraca, barraca_id)
    if barraca is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Barraca não encontrada",
        )
    return barraca


async def _loja_ou_404(sessao: AsyncSession, loja_id: uuid.UUID) -> Loja:
    loja = await sessao.get(Loja, loja_id)
    if loja is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Loja não encontrada",
        )
    return loja


def _resposta_loja(loja: Loja, total_barracas: int = 0) -> LojaResponse:
    return LojaResponse(
        id=loja.id,
        nome=loja.nome,
        slug=loja.slug,
        ativa=loja.ativa,
        criado_em=loja.criado_em,
        total_barracas=total_barracas,
    )


async def _loja_de_destino(sessao: AsyncSession, loja_id: uuid.UUID | None) -> Loja:
    """Loja da nova barraca: a informada pelo ADMIN ou a loja padrão (v1)."""
    alvo = loja_id if loja_id is not None else LOJA_PADRAO_ID
    loja = await sessao.get(Loja, alvo)
    if loja is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Loja não encontrada",
        )
    return loja


# ---------------------------------------------------------------------------
# Lojas (hierarquia v2 — issue #90)
# ---------------------------------------------------------------------------


@router.post(
    "/lojas",
    response_model=LojaResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Cria uma loja",
)
async def criar_loja(
    dados: LojaCreate,
    sessao: SessaoDep,
    admin: AdminDep,
    request: Request,
) -> LojaResponse:
    """Cria a loja (somente ADMIN); o slug é único e serve de identificador estável."""
    existente = (
        await sessao.execute(select(Loja).where(Loja.slug == dados.slug))
    ).scalar_one_or_none()
    if existente is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Slug já utilizado por outra loja",
        )

    loja = Loja(nome=dados.nome, slug=dados.slug, ativa=dados.ativa)
    try:
        sessao.add(loja)
        await sessao.flush()
    except IntegrityError as exc:
        # Corrida check-then-insert entre réplicas: o slug único decide.
        await sessao.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Slug já utilizado por outra loja",
        ) from exc

    await registrar_auditoria(
        sessao,
        acao="LOJA_CRIADA",
        usuario=admin,
        loja_id=loja.id,
        recurso_tipo="loja",
        recurso_id=str(loja.id),
        detalhes={"nome": loja.nome, "slug": loja.slug},
        request=request,
    )
    return _resposta_loja(loja)


@router.get("/lojas", response_model=list[LojaResponse], summary="Lista lojas")
async def listar_lojas(sessao: SessaoDep) -> list[LojaResponse]:
    """Lista todas as lojas com a contagem de barracas de cada uma."""
    contagens = dict(
        (await sessao.execute(select(Barraca.loja_id, func.count()).group_by(Barraca.loja_id))).all()
    )
    lojas = (await sessao.execute(select(Loja).order_by(Loja.criado_em))).scalars().all()
    return [_resposta_loja(loja, int(contagens.get(loja.id, 0))) for loja in lojas]


@router.patch(
    "/lojas/{loja_id}",
    response_model=LojaResponse,
    summary="Atualiza nome/ativação da loja",
)
async def atualizar_loja(
    loja_id: uuid.UUID,
    dados: LojaUpdate,
    sessao: SessaoDep,
    admin: AdminDep,
    request: Request,
) -> LojaResponse:
    """Atualiza a loja; desativada, bloqueia login e tokens dos seus usuários."""
    if dados.nome is None and dados.ativa is None:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Informe ao menos um campo para atualizar (nome ou ativa)",
        )

    loja = await _loja_ou_404(sessao, loja_id)
    if dados.nome is not None:
        loja.nome = dados.nome
    if dados.ativa is not None:
        loja.ativa = dados.ativa
    await sessao.flush()

    if dados.ativa is False:
        # Mesmo efeito do bloqueio de barraca: derruba as sessões de TODOS os
        # operadores da loja (LOJA e BARRACA das barracas dela) em um único
        # UPDATE em lote. Sem isso, refresh tokens de barraca emitidos antes do
        # bloqueio voltariam a valer se a loja fosse reativada.
        await revogar_refresh_tokens_da_loja(sessao, loja.id)

    await registrar_auditoria(
        sessao,
        acao="LOJA_ATUALIZADA",
        usuario=admin,
        loja_id=loja.id,
        recurso_tipo="loja",
        recurso_id=str(loja.id),
        detalhes={"nome": loja.nome, "ativa": loja.ativa},
        request=request,
    )
    total = (
        await sessao.execute(
            select(func.count()).select_from(Barraca).where(Barraca.loja_id == loja.id)
        )
    ).scalar_one()
    return _resposta_loja(loja, int(total))


# ---------------------------------------------------------------------------
# Barracas
# ---------------------------------------------------------------------------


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
    """Cria o tenant e o login compartilhado da barraca (somente ADMIN).

    Sem `loja_id`, a barraca entra na loja padrão — o contrato v1 continua
    válido. Com `loja_id`, o ADMIN pode povoar qualquer loja.
    """
    existente = (
        await sessao.execute(select(Usuario).where(Usuario.login == dados.login))
    ).scalar_one_or_none()
    if existente is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="Login já utilizado por outra credencial",
        )

    loja = await _loja_de_destino(sessao, dados.loja_id)

    barraca = Barraca(nome=dados.nome, ativa=True, loja_id=loja.id)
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
        usuario=admin,
        barraca_id=barraca.id,
        loja_id=loja.id,
        recurso_tipo="barraca",
        recurso_id=str(barraca.id),
        detalhes={"nome": barraca.nome, "login": usuario.login, "loja_id": str(loja.id)},
        request=request,
    )

    return resposta_barraca(barraca, usuario)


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
            por_barraca[barraca.id] = resposta_barraca(barraca, usuario)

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
    usuario = await credencial_da_barraca(sessao, barraca_id)

    barraca.ativa = dados.ativa
    if not dados.ativa:
        await revogar_refresh_tokens(sessao, usuario.id)

    await sessao.flush()
    await registrar_auditoria(
        sessao,
        acao="BARRACA_STATUS_ALTERADO",
        usuario=admin,
        barraca_id=barraca.id,
        loja_id=barraca.loja_id,
        recurso_tipo="barraca",
        recurso_id=str(barraca.id),
        detalhes={"ativa": dados.ativa, "login": usuario.login},
        request=request,
    )
    return resposta_barraca(barraca, usuario)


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
    usuario = await credencial_da_barraca(sessao, barraca_id)

    usuario.senha_hash = hash_senha(dados.senha_nova)
    await revogar_refresh_tokens(sessao, usuario.id)
    await sessao.flush()
    await registrar_auditoria(
        sessao,
        acao="BARRACA_SENHA_RESETADA",
        usuario=admin,
        barraca_id=barraca.id,
        loja_id=barraca.loja_id,
        recurso_tipo="barraca",
        recurso_id=str(barraca.id),
        detalhes={"login": usuario.login},
        request=request,
    )

    return MensagemResponse(mensagem=f"Senha da credencial da {barraca.nome} redefinida")
