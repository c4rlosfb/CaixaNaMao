"""Rotas OAuth 2.0 (Authorization Code + PKCE) — issue #62."""

from __future__ import annotations

import logging
import secrets
import uuid
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app import oauth
from app.auditoria import registrar_auditoria, registrar_falha_login
from app.config import settings
from app.deps import get_sessao
from app.models.entities import Barraca, Loja, OAuthState, Usuario
from app.oauth import (
    OAuthConfigError,
    OAuthProviderError,
    OAuthValidationError,
    PerfilOAuth,
)
from app.schemas import OAuthCallbackRequest, OAuthLoginResponse, TokenResponse
from app.security import criar_access_token, hash_senha
from app.tokens import emitir_refresh_token, nome_barraca
from app.utils import expirado, utcnow

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/auth/oauth", tags=["oauth"])

SessaoDep = Depends(get_sessao)


async def _consumir_state(
    sessao: AsyncSession, provider: str, state: str
) -> OAuthState | None:
    """Valida e consome o state (one-time use) em uma transação própria."""
    registro = (
        await sessao.execute(
            select(OAuthState).where(OAuthState.state == state).with_for_update()
        )
    ).scalar_one_or_none()
    if registro is None:
        return None

    valido = registro.provider == provider and not expirado(registro.expira_em)
    await sessao.delete(registro)
    await sessao.commit()
    return registro if valido else None


async def _barraca_padrao_oauth(sessao: AsyncSession) -> Barraca:
    """Resolve o tenant padrão do OAuth.

    Usa OAUTH_DEFAULT_BARRACA_ID quando ele existe; se a instalação ainda não
    tiver esse UUID (bancos criados antes da #70), cai para a primeira barraca
    ativa em vez de recusar todo login OAuth.
    """
    configurada = (settings.oauth_default_barraca_id or "").strip()
    barraca: Barraca | None = None
    if configurada:
        try:
            # A barraca só serve se a loja dela estiver ativa (hierarquia v2).
            barraca = (
                await sessao.execute(
                    select(Barraca)
                    .join(Loja, Loja.id == Barraca.loja_id)
                    .where(
                        Barraca.id == uuid.UUID(configurada),
                        Barraca.ativa.is_(True),
                        Loja.ativa.is_(True),
                    )
                )
            ).scalar_one_or_none()
        except (ValueError, AttributeError):
            logger.warning("OAUTH_DEFAULT_BARRACA_ID inválido; usando a primeira barraca ativa")

    if barraca is None or not barraca.ativa:
        barraca = (
            await sessao.execute(
                select(Barraca)
                .join(Loja, Loja.id == Barraca.loja_id)
                .where(Barraca.ativa.is_(True), Loja.ativa.is_(True))
                .order_by(Barraca.criado_em)
                .limit(1)
            )
        ).scalar_one_or_none()
    if barraca is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Nenhuma barraca ativa disponível para vincular o operador OAuth",
        )
    return barraca


async def _upsert_usuario_oauth(
    sessao: AsyncSession, perfil: PerfilOAuth
) -> tuple[Usuario, Barraca | None]:
    """Cria/atualiza a identidade OAuth e devolve (usuário, barraca)."""
    email = (perfil.email or "").strip().lower()
    eh_admin = email in settings.oauth_admin_emails_list
    barraca: Barraca | None = None

    if not eh_admin:
        barraca = await _barraca_padrao_oauth(sessao)

    usuario = (
        await sessao.execute(
            select(Usuario).where(
                Usuario.oauth_provider == perfil.provider,
                Usuario.oauth_sub == perfil.sub,
            )
        )
    ).scalar_one_or_none()

    if usuario is not None:
        if not usuario.ativo:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Usuário OAuth desativado",
            )
        usuario.email = email or usuario.email
        usuario.nome = (perfil.nome or usuario.nome or email or perfil.sub)[:120]
        usuario.avatar_url = perfil.avatar_url or usuario.avatar_url
        usuario.role = "ADMIN" if eh_admin else "BARRACA"
        if eh_admin:
            usuario.barraca_id = None
        else:
            alvo_id = usuario.barraca_id or (barraca.id if barraca is not None else None)
            alvo = await sessao.get(Barraca, alvo_id) if alvo_id is not None else None
            if alvo is None or not alvo.ativa:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="A barraca vinculada ao operador OAuth está inativa",
                )
            loja = await sessao.get(Loja, alvo.loja_id)
            if loja is None or not loja.ativa:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="A loja da barraca vinculada ao operador OAuth está inativa",
                )
            usuario.barraca_id = alvo.id
            barraca = alvo
        await sessao.flush()
        return usuario, barraca if usuario.barraca_id is not None else None

    if not eh_admin and barraca is None:  # pragma: no cover - defensivo
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Nenhuma barraca ativa disponível para vincular o operador OAuth",
        )

    login = oauth.oauth_user_login(perfil.provider, perfil.sub)
    existente_login = (
        await sessao.execute(select(Usuario).where(Usuario.login == login))
    ).scalar_one_or_none()
    if existente_login is not None:
        # Colisão extremamente improvável (sub do provedor); usa o hash completo
        # para não reutilizar silenciosamente uma credencial de outra pessoa.
        login = oauth.oauth_user_login(
            perfil.provider, f"{perfil.sub}:{secrets.token_urlsafe(8)}"
        )

    usuario = Usuario(
        nome=(perfil.nome or email or perfil.sub)[:120],
        login=login,
        # Conta OAuth não tem senha local utilizável; o hash aleatório mantém
        # a coluna NOT NULL sem permitir login por senha adivinhada.
        senha_hash=hash_senha(secrets.token_urlsafe(24)),
        role="ADMIN" if eh_admin else "BARRACA",
        barraca_id=None if eh_admin else barraca.id if barraca is not None else None,
        oauth_provider=perfil.provider,
        oauth_sub=perfil.sub[:255],
        email=email[:320] or None,
        avatar_url=perfil.avatar_url[:500] if perfil.avatar_url else None,
        ativo=True,
    )
    sessao.add(usuario)
    await sessao.flush()
    return usuario, barraca


async def _falha_oauth(
    sessao: AsyncSession,
    request: Request,
    *,
    provider: str,
    motivo: str,
    status_code: int,
    usuario: Usuario | None = None,
) -> None:
    """Audita e responde uma falha de callback sem vazar detalhes do provedor."""
    await sessao.rollback()
    await registrar_falha_login(
        sessao,
        motivo=motivo,
        request=request,
        usuario=usuario,
        provider=provider,
    )
    raise HTTPException(status_code=status_code, detail=motivo)


@router.get(
    "/{provider}/login",
    response_model=OAuthLoginResponse,
    summary="Inicia o fluxo OAuth 2.0 + PKCE",
)
async def iniciar_login_oauth(
    provider: str,
    sessao: AsyncSession = SessaoDep,
    code_challenge: str = Query(
        ...,
        min_length=43,
        max_length=128,
        pattern=r"^[A-Za-z0-9_-]+$",
        description="PKCE S256 code_challenge gerado pelo PWA",
    ),
    code_challenge_method: str = Query("S256", pattern="^S256$"),
    redirect_uri: str | None = Query(default=None, max_length=500),
) -> OAuthLoginResponse:
    """Gera state + URL de autorização; não redireciona o navegador no servidor."""
    provider = (provider or "").strip().lower()
    try:
        redirect = oauth.validar_redirect_uri(redirect_uri)
        state = oauth.gerar_state()
        authorization_url = oauth.montar_url_autorizacao(
            provider=provider,
            state=state,
            code_challenge=code_challenge,
            redirect_uri=redirect,
        )
    except OAuthConfigError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except OAuthValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    sessao.add(
        OAuthState(
            state=state,
            provider=provider,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            redirect_uri=redirect,
            expira_em=utcnow() + timedelta(seconds=settings.oauth_state_ttl_segundos),
        )
    )
    await sessao.flush()
    return OAuthLoginResponse(
        authorization_url=authorization_url,
        state=state,
        provider=provider,  # type: ignore[arg-type]
        expires_in=settings.oauth_state_ttl_segundos,
    )


@router.post(
    "/{provider}/callback",
    response_model=TokenResponse,
    summary="Conclui o callback OAuth, cria/vincular usuário e emite JWT",
)
async def callback_oauth(
    provider: str,
    dados: OAuthCallbackRequest,
    request: Request,
    sessao: AsyncSession = SessaoDep,
) -> TokenResponse:
    """Valida state/PKCE, troca o code e devolve o par de tokens do CaixaNaMão."""
    provider = (provider or "").strip().lower()
    try:
        oauth.config_do_provedor(provider)  # falha cedo se não configurado
    except OAuthConfigError as exc:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)) from exc
    except OAuthValidationError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    estado = await _consumir_state(sessao, provider, dados.state)
    if estado is None:
        await _falha_oauth(
            sessao,
            request,
            provider=provider,
            motivo="State OAuth inválido, expirado ou já utilizado",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    if dados.redirect_uri and dados.redirect_uri != estado.redirect_uri:
        await _falha_oauth(
            sessao,
            request,
            provider=provider,
            motivo="redirect_uri do callback diverge da URI registrada no state",
            status_code=status.HTTP_400_BAD_REQUEST,
        )

    try:
        oauth.validar_code_verifier(dados.code_verifier)
        if not oauth.pkce_confere(dados.code_verifier, estado.code_challenge):
            raise OAuthValidationError("PKCE inválido: code_verifier não corresponde ao challenge")
        access_token_provider = await oauth.trocar_codigo_por_token(
            provider=provider,
            code=dados.code,
            code_verifier=dados.code_verifier,
            redirect_uri=estado.redirect_uri,
        )
        perfil = await oauth.obter_perfil(
            provider=provider, access_token=access_token_provider
        )
        usuario, barraca = await _upsert_usuario_oauth(sessao, perfil)
    except OAuthValidationError as exc:
        await _falha_oauth(
            sessao,
            request,
            provider=provider,
            motivo=str(exc),
            status_code=status.HTTP_400_BAD_REQUEST,
        )
    except OAuthProviderError as exc:
        await _falha_oauth(
            sessao,
            request,
            provider=provider,
            motivo=str(exc),
            status_code=status.HTTP_502_BAD_GATEWAY,
        )
    except HTTPException as exc:
        await sessao.rollback()
        await registrar_falha_login(
            sessao,
            motivo=str(exc.detail),
            request=request,
            provider=provider,
        )
        raise

    acesso, expires_in = criar_access_token(usuario, auth_method="oauth2")
    refresh_token = await emitir_refresh_token(sessao, usuario)
    loja_da_barraca = await sessao.get(Loja, barraca.loja_id) if barraca is not None else None
    await registrar_auditoria(
        sessao,
        acao="LOGIN_OAUTH",
        usuario=usuario,
        oauth_provider=provider,
        loja_id=usuario.loja_id or (barraca.loja_id if barraca is not None else None),
        recurso_tipo="usuario",
        recurso_id=str(usuario.id),
        detalhes={"auth_method": "oauth2", "provider": provider},
        request=request,
    )

    return TokenResponse(
        access_token=acesso,
        refresh_token=refresh_token,
        expires_in=expires_in,
        role=usuario.role,  # type: ignore[arg-type]
        barraca_id=usuario.barraca_id,
        loja_id=usuario.loja_id or (barraca.loja_id if barraca is not None else None),
        nome=usuario.nome,
        email=usuario.email,
        oauth_provider=provider,
        auth_method="oauth2",
        nome_barraca=barraca.nome if barraca is not None else await nome_barraca(sessao, usuario),
        nome_loja=loja_da_barraca.nome if loja_da_barraca is not None else None,
    )
