"""Emissão de refresh tokens e helpers de resposta compartilhados."""

from __future__ import annotations

from datetime import timedelta

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.entities import Barraca, RefreshToken, Usuario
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
    """Nome do tenant para a resposta de login (None para ADMIN)."""
    if usuario.barraca_id is None:
        return None
    barraca = await sessao.get(Barraca, usuario.barraca_id)
    return barraca.nome if barraca is not None else None
