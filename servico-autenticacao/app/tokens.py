"""Helpers compartilhados de credencial/tenant e emissão de refresh tokens."""

from __future__ import annotations

import uuid
from datetime import timedelta

from fastapi import HTTPException, status
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.entities import Barraca, RefreshToken, Usuario
from app.schemas import BarracaResponse
from app.security import gerar_refresh_token, hash_refresh_token
from app.utils import utcnow


async def emitir_refresh_token(sessao: AsyncSession, usuario: Usuario) -> str:
    """Cria e persiste um refresh token opaco; devolve o valor em claro (uma vez)."""
    token = gerar_refresh_token()
    sessao.add(
        RefreshToken(
            usuario_id=usuario.id,
            token_hash=hash_refresh_token(token),
            expira_em=utcnow() + timedelta(days=settings.refresh_token_expire_days),
            revogado=False,
        )
    )
    await sessao.flush()
    return token


async def nome_barraca(sessao: AsyncSession, usuario: Usuario) -> str | None:
    """Nome do tenant para a resposta de login (None para ADMIN/LOJA)."""
    if usuario.barraca_id is None:
        return None
    barraca = await sessao.get(Barraca, usuario.barraca_id)
    return barraca.nome if barraca is not None else None


def resposta_barraca(barraca: Barraca, usuario: Usuario | None) -> BarracaResponse:
    """Serializa barraca + credencial (nunca expõe o hash)."""
    return BarracaResponse(
        id=barraca.id,
        nome=barraca.nome,
        ativa=barraca.ativa,
        criado_em=barraca.criado_em,
        loja_id=barraca.loja_id,
        login=usuario.login if usuario else None,
        usuario_id=usuario.id if usuario else None,
        usuario_ativo=usuario.ativo if usuario else None,
    )


async def revogar_refresh_tokens(sessao: AsyncSession, usuario_id: uuid.UUID) -> None:
    """Revoga todos os refresh tokens válidos de um usuário (bloqueio/reset)."""
    await sessao.execute(
        update(RefreshToken)
        .where(RefreshToken.usuario_id == usuario_id, RefreshToken.revogado.is_(False))
        .values(revogado=True)
    )


async def credencial_da_barraca(sessao: AsyncSession, barraca_id: uuid.UUID) -> Usuario:
    """Credencial compartilhada (`BARRACA`) do tenant; 404 se não existir."""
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
