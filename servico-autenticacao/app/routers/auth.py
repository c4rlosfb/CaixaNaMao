"""Rotas públicas de autenticação: login, OAuth, refresh e perfil."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auditoria import registrar_auditoria, registrar_falha_login
from app.deps import get_current_user, get_sessao
from app.models.entities import Barraca, Loja, RefreshToken, Usuario
from app.schemas import (
    AccessTokenResponse,
    LoginRequest,
    MeResponse,
    RefreshRequest,
    TokenResponse,
)
from app.security import (
    criar_access_token,
    hash_refresh_token,
    queimar_tempo_senha,
    verificar_senha,
)
from app.tokens import emitir_refresh_token
from app.utils import expirado

router = APIRouter(prefix="/auth", tags=["auth"])

SessaoDep = Annotated[AsyncSession, Depends(get_sessao)]
UsuarioDep = Annotated[Usuario, Depends(get_current_user)]


def _auth_method(usuario: Usuario) -> str:
    return "oauth2" if usuario.oauth_provider in {"google", "github"} else "password"


async def _validar_acesso(usuario: Usuario, sessao: AsyncSession) -> Barraca | Loja | None:
    """Regras de acesso comuns a login e refresh (usuário + tenant ativos).

    Returns:
        A barraca do operador `BARRACA`, a loja do operador `LOJA` ou None (ADMIN).

    Raises:
        HTTPException 403: usuário, barraca ou loja desativados.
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
        loja = await sessao.get(Loja, barraca.loja_id)
        if loja is None or not loja.ativa:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Acesso da loja desativado",
            )
        return barraca

    if usuario.role == "LOJA":
        loja = await sessao.get(Loja, usuario.loja_id) if usuario.loja_id else None
        if loja is None or not loja.ativa:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Acesso da loja desativado",
            )
        return loja

    return None


@router.post("/login", response_model=TokenResponse, summary="Autentica credencial")
async def login(dados: LoginRequest, sessao: SessaoDep, request: Request) -> TokenResponse:
    """Autentica a credencial compartilhada da barraca ou o login mestre.

    A falha de credencial é sempre o mesmo 401: não revela se o login existe.
    Cada tentativa (sucesso ou falha) gera um evento de auditoria.
    """
    usuario = (
        await sessao.execute(select(Usuario).where(Usuario.login == dados.login))
    ).scalar_one_or_none()

    if usuario is None:
        # Gasta o mesmo tempo do caminho feliz: evita enumeração por timing.
        queimar_tempo_senha(dados.senha)
        await registrar_falha_login(
            sessao,
            motivo="Credenciais inválidas",
            request=request,
            login=dados.login,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Credenciais inválidas",
            headers={"WWW-Authenticate": "Bearer"},
        )

    if not verificar_senha(dados.senha, usuario.senha_hash):
        await registrar_falha_login(
            sessao,
            motivo="Credenciais inválidas",
            request=request,
            usuario=usuario,
            login=dados.login,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Credenciais inválidas",
            headers={"WWW-Authenticate": "Bearer"},
        )

    try:
        acesso = await _validar_acesso(usuario, sessao)
    except HTTPException as exc:
        await registrar_falha_login(
            sessao,
            motivo=str(exc.detail),
            request=request,
            usuario=usuario,
            login=dados.login,
        )
        raise

    barraca = acesso if isinstance(acesso, Barraca) else None
    loja = acesso if isinstance(acesso, Loja) else None

    access_token, expires_in = criar_access_token(usuario, auth_method="password")
    refresh_token = await emitir_refresh_token(sessao, usuario)
    await registrar_auditoria(
        sessao,
        acao="LOGIN_LOCAL",
        usuario=usuario,
        barraca_id=barraca.id if barraca is not None else None,
        loja_id=loja.id if loja is not None else (barraca.loja_id if barraca else None),
        recurso_tipo="usuario",
        recurso_id=str(usuario.id),
        detalhes={"login": usuario.login, "auth_method": "password"},
        request=request,
    )

    return TokenResponse(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_in=expires_in,
        role=usuario.role,  # type: ignore[arg-type]
        barraca_id=usuario.barraca_id,
        loja_id=usuario.loja_id or (barraca.loja_id if barraca else None),
        nome=usuario.nome,
        email=usuario.email,
        oauth_provider=usuario.oauth_provider or "local",
        auth_method="password",
        nome_barraca=barraca.nome if barraca is not None else None,
        nome_loja=loja.nome if loja is not None else None,
    )


@router.post("/refresh", response_model=AccessTokenResponse, summary="Renova o access token")
async def refresh(dados: RefreshRequest, sessao: SessaoDep, request: Request) -> AccessTokenResponse:
    """Troca um refresh token válido por um novo access token."""
    registro = (
        await sessao.execute(
            select(RefreshToken).where(RefreshToken.token_hash == hash_refresh_token(dados.refresh_token))
        )
    ).scalar_one_or_none()

    if registro is None or registro.revogado or expirado(registro.expira_em):
        usuario = await sessao.get(Usuario, registro.usuario_id) if registro is not None else None
        await registrar_falha_login(
            sessao,
            motivo="Refresh token inválido ou expirado",
            request=request,
            usuario=usuario,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token inválido ou expirado",
        )

    usuario = await sessao.get(Usuario, registro.usuario_id)
    if usuario is None:
        await registrar_falha_login(
            sessao,
            motivo="Refresh token sem usuário válido",
            request=request,
        )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Refresh token inválido ou expirado",
        )

    try:
        acesso = await _validar_acesso(usuario, sessao)
    except HTTPException as exc:
        await registrar_falha_login(
            sessao,
            motivo=str(exc.detail),
            request=request,
            usuario=usuario,
        )
        raise

    if isinstance(acesso, Loja):
        loja_id_refresh = acesso.id
    elif isinstance(acesso, Barraca):
        loja_id_refresh = acesso.loja_id
    else:
        loja_id_refresh = None
    access_token, expires_in = criar_access_token(usuario, auth_method=_auth_method(usuario))
    await registrar_auditoria(
        sessao,
        acao="REFRESH_TOKEN",
        usuario=usuario,
        loja_id=loja_id_refresh,
        recurso_tipo="usuario",
        recurso_id=str(usuario.id),
        detalhes={"auth_method": _auth_method(usuario)},
        request=request,
    )
    return AccessTokenResponse(access_token=access_token, expires_in=expires_in)


@router.get("/me", response_model=MeResponse, summary="Perfil autenticado")
async def me(usuario: UsuarioDep, sessao: SessaoDep) -> MeResponse:
    """Devolve o perfil do usuário do token e o tenant a que pertence."""
    barraca = await sessao.get(Barraca, usuario.barraca_id) if usuario.barraca_id else None
    loja_id = usuario.loja_id or (barraca.loja_id if barraca else None)
    loja = await sessao.get(Loja, loja_id) if loja_id else None

    return MeResponse(
        id=usuario.id,
        nome=usuario.nome,
        login=usuario.login,
        role=usuario.role,  # type: ignore[arg-type]
        ativo=usuario.ativo,
        barraca_id=usuario.barraca_id,
        loja_id=loja_id,
        barraca_nome=barraca.nome if barraca else None,
        barraca_ativa=barraca.ativa if barraca else None,
        nome_loja=loja.nome if loja else None,
        email=usuario.email,
        oauth_provider=usuario.oauth_provider or "local",
        auth_method=_auth_method(usuario),
        avatar_url=usuario.avatar_url,
    )
