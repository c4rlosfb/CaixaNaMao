"""Rotas públicas de autenticação: login, refresh e perfil."""

from __future__ import annotations

from datetime import timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.deps import get_current_user, get_sessao
from app.models.entities import Barraca, RefreshToken, Usuario
from app.schemas import (
    AccessTokenResponse,
    LoginRequest,
    MeResponse,
    RefreshRequest,
    TokenResponse,
)
from app.security import (
    criar_access_token,
    gerar_refresh_token,
    hash_refresh_token,
    queimar_tempo_senha,
    verificar_senha,
)
from app.utils import expirado, utcnow

router = APIRouter(prefix="/auth", tags=["auth"])

SessaoDep = Annotated[AsyncSession, Depends(get_sessao)]
UsuarioDep = Annotated[Usuario, Depends(get_current_user)]


async def _emitir_refresh_token(sessao: AsyncSession, usuario: Usuario) -> str:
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


async def _validar_acesso(usuario: Usuario, sessao: AsyncSession) -> Barraca | None:
    """Regras de acesso comuns a login e refresh (usuário + barraca ativos).

    Raises:
        HTTPException 403: usuário ou barraca desativados.
    """
    if not usuario.ativo:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Usuário desativado",
        )

    if usuario.role == "BARRACA":
        barraca = await sessao.get(Barraca, usuario.barraca_id)
        if barraca is None or not barraca.ativa:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Acesso da barraca desativado",
            )
        return barraca

    return None


@router.post("/login", response_model=TokenResponse, summary="Autentica credencial")
async def login(dados: LoginRequest, sessao: SessaoDep) -> TokenResponse:
    """Autentica a credencial compartilhada da barraca ou o login mestre.

    A falha de credencial é sempre o mesmo 401: não revela se o login existe.
    """
    usuario = (
        await sessao.execute(select(Usuario).where(Usuario.login == dados.login))
    ).scalar_one_or_none()

    if usuario is None:
        # Gasta o mesmo tempo do caminho feliz: evita enumeração por timing.
        queimar_tempo_senha(dados.senha)
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Credenciais inválidas",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not verificar_senha(dados.senha, usuario.senha_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Credenciais inválidas",
            headers={"WWW-Authenticate": "Bearer"},
        )

    await _validar_acesso(usuario, sessao)

    access_token, expires_in = criar_access_token(usuario)
    refresh_token = await _emitir_refresh_token(sessao, usuario)

    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_in=expires_in,
        role=usuario.role,
        barraca_id=usuario.barraca_id,
    )


@router.post("/refresh", response_model=AccessTokenResponse, summary="Renova o access token")
async def refresh(dados: RefreshRequest, sessao: SessaoDep) -> AccessTokenResponse:
    """Troca um refresh token válido por um novo access token."""
    registro = (
        await sessao.execute(
            select(RefreshToken).where(RefreshToken.token_hash == hash_refresh_token(dados.refresh_token))
        )
    ).scalar_one_or_none()

    if registro is None or registro.revogado or expirado(registro.expira_em):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token inválido ou expirado",
        )

    usuario = await sessao.get(Usuario, registro.usuario_id)
    if usuario is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token inválido ou expirado",
        )

    await _validar_acesso(usuario, sessao)

    access_token, expires_in = criar_access_token(usuario)
    return AccessTokenResponse(access_token=access_token, expires_in=expires_in)


@router.get("/me", response_model=MeResponse, summary="Perfil autenticado")
async def me(usuario: UsuarioDep, sessao: SessaoDep) -> MeResponse:
    """Devolve o perfil do usuário do token e a barraca a que pertence."""
    barraca = await sessao.get(Barraca, usuario.barraca_id) if usuario.barraca_id else None

    return MeResponse(
        id=usuario.id,
        nome=usuario.nome,
        login=usuario.login,
        role=usuario.role,
        ativo=usuario.ativo,
        barraca_id=usuario.barraca_id,
        barraca_nome=barraca.nome if barraca else None,
        barraca_ativa=barraca.ativa if barraca else None,
    )
