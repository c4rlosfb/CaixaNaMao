"""Testes do fluxo OAuth 2.0 + PKCE e da identidade criada (issue #62)."""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import AsyncMock

import httpx
import jwt
import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from app import oauth
from app.config import settings
from app.models.entities import AuditLog, OAuthState, Usuario
from app.oauth import PerfilOAuth
from app.utils import utcnow
from tests.conftest import TEST_JWT_SECRET

pytestmark = pytest.mark.asyncio

REDIRECT = "https://pwa.exemplo.com/"


def _verifier_e_challenge() -> tuple[str, str]:
    verifier = oauth.gerar_state()  # 43 chars, charset compatível com RFC 7636
    return verifier, oauth.calcular_code_challenge(verifier)


async def _iniciar(client: AsyncClient, provider: str = "google") -> tuple[dict, str]:
    verifier, challenge = _verifier_e_challenge()
    resposta = await client.get(
        f"/auth/oauth/{provider}/login",
        params={
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "redirect_uri": REDIRECT,
        },
    )
    assert resposta.status_code == 200, resposta.text
    return resposta.json(), verifier


def _headers_admin() -> dict[str, str]:
    from tests.conftest import autorizacao, token_manual

    return autorizacao(
        token_manual(
            {
                "sub": str(uuid.uuid4()),
                "role": "ADMIN",
                "barraca_id": None,
                "exp": utcnow() + timedelta(minutes=5),
            }
        )
    )


async def test_login_google_retorna_url_state_e_persiste_state(
    client: AsyncClient, dados: dict, session_factory
) -> None:
    corpo, verifier = await _iniciar(client)
    assert corpo["provider"] == "google"
    assert corpo["authorization_url"].startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    assert "code_challenge_method=S256" in corpo["authorization_url"]
    assert "client_id=google-client-teste" in corpo["authorization_url"]
    assert corpo["state"]

    async with session_factory() as sessao:
        estado = await sessao.get(OAuthState, corpo["state"])
        assert estado is not None
        assert estado.provider == "google"
        assert estado.code_challenge == oauth.calcular_code_challenge(verifier)
        assert estado.redirect_uri == REDIRECT


async def test_login_provider_nao_configurado_retorna_503(
    client: AsyncClient, dados: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "oauth_google_client_id", "")
    resposta = await client.get(
        "/auth/oauth/google/login",
        params={
            "code_challenge": oauth.calcular_code_challenge(oauth.gerar_state()),
            "redirect_uri": REDIRECT,
        },
    )
    assert resposta.status_code == 503


async def test_login_rejeita_redirect_fora_da_allowlist(
    client: AsyncClient, dados: dict
) -> None:
    resposta = await client.get(
        "/auth/oauth/google/login",
        params={
            "code_challenge": oauth.calcular_code_challenge(oauth.gerar_state()),
            "redirect_uri": "https://malicioso.exemplo.com/callback",
        },
    )
    assert resposta.status_code == 400


async def test_login_rejeita_redirect_arbitrario_quando_allowlist_vazia(
    client: AsyncClient, dados: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fail-closed: allowlist vazia aceita somente OAUTH_REDIRECT_URI."""
    monkeypatch.setattr(settings, "oauth_allowed_redirect_uris", "")
    monkeypatch.setattr(settings, "oauth_redirect_uri", REDIRECT)
    challenge = oauth.calcular_code_challenge(oauth.gerar_state())

    for uri_invalida in (
        "https://evil.example/steal",
        "ftp://localhost:8443/",
        "https://outro-host.local:8443/",
    ):
        recusado = await client.get(
            "/auth/oauth/google/login",
            params={
                "code_challenge": challenge,
                "redirect_uri": uri_invalida,
            },
        )
        assert recusado.status_code == 400

    aceito = await client.get(
        "/auth/oauth/google/login",
        params={
            "code_challenge": challenge,
            "redirect_uri": REDIRECT,
        },
    )
    assert aceito.status_code == 200


async def test_callback_google_cria_usuario_barrraca_e_jwt_enriquecido(
    client: AsyncClient,
    dados: dict,
    session_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "oauth_default_barraca_id", str(dados["barraca01_id"]))
    monkeypatch.setattr(oauth, "trocar_codigo_por_token", AsyncMock(return_value="provider-token"))
    monkeypatch.setattr(
        oauth,
        "obter_perfil",
        AsyncMock(
            return_value=PerfilOAuth(
                provider="google",
                sub="google-sub-123",
                email="vendedor@exemplo.com",
                nome="Vendedor OAuth",
                avatar_url="https://exemplo.com/avatar.png",
            )
        ),
    )
    corpo_login, verifier = await _iniciar(client)

    resposta = await client.post(
        "/auth/oauth/google/callback",
        json={
            "code": "authorization-code",
            "state": corpo_login["state"],
            "code_verifier": verifier,
            "redirect_uri": REDIRECT,
        },
    )

    assert resposta.status_code == 200, resposta.text
    corpo = resposta.json()
    assert corpo["role"] == "BARRACA"
    assert corpo["barraca_id"] == str(dados["barraca01_id"])
    assert corpo["email"] == "vendedor@exemplo.com"
    assert corpo["oauth_provider"] == "google"
    assert corpo["auth_method"] == "oauth2"
    assert corpo["nome"] == "Vendedor OAuth"
    assert corpo["nome_barraca"] == "Barraca 01"

    repetido = await client.post(
        "/auth/oauth/google/callback",
        json={
            "code": "authorization-code",
            "state": corpo_login["state"],
            "code_verifier": verifier,
            "redirect_uri": REDIRECT,
        },
    )
    assert repetido.status_code == 400
    assert "state" in repetido.json()["detail"].lower()

    claims = jwt.decode(corpo["access_token"], TEST_JWT_SECRET, algorithms=["HS256"])
    assert claims["email"] == "vendedor@exemplo.com"
    assert claims["nome"] == "Vendedor OAuth"
    assert claims["oauth_provider"] == "google"
    assert claims["auth_method"] == "oauth2"
    assert claims["barraca_id"] == str(dados["barraca01_id"])

    async with session_factory() as sessao:
        usuario = (
            await sessao.execute(select(Usuario).where(Usuario.oauth_sub == "google-sub-123"))
        ).scalar_one()
        assert usuario.oauth_provider == "google"
        assert usuario.role == "BARRACA"
        assert usuario.barraca_id == dados["barraca01_id"]
        evento = (
            await sessao.execute(
                select(AuditLog).where(
                    AuditLog.usuario_id == usuario.id,
                    AuditLog.acao == "LOGIN_OAUTH",
                )
            )
        ).scalar_one()
        assert evento.sucesso is True
        assert evento.oauth_provider == "google"
        assert evento.barraca_id == dados["barraca01_id"]


async def test_callback_reutiliza_identidade_oauth_e_atualiza_perfil(
    client: AsyncClient,
    dados: dict,
    session_factory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "oauth_default_barraca_id", str(dados["barraca01_id"]))
    monkeypatch.setattr(oauth, "trocar_codigo_por_token", AsyncMock(return_value="provider-token"))
    perfis = [
        PerfilOAuth("google", "sub-repetido", "a@exemplo.com", "Nome A", None),
        PerfilOAuth("google", "sub-repetido", "a@exemplo.com", "Nome B", "https://avatar.b"),
    ]
    monkeypatch.setattr(oauth, "obter_perfil", AsyncMock(side_effect=perfis))

    for _ in range(2):
        corpo_login, verifier = await _iniciar(client)
        resposta = await client.post(
            "/auth/oauth/google/callback",
            json={"code": "c", "state": corpo_login["state"], "code_verifier": verifier},
        )
        assert resposta.status_code == 200, resposta.text

    async with session_factory() as sessao:
        total = await sessao.scalar(select(func.count()).select_from(Usuario))
        assert total == 6  # 5 da fixture + 1 identidade OAuth
        usuario = (
            await sessao.execute(select(Usuario).where(Usuario.oauth_sub == "sub-repetido"))
        ).scalar_one()
        assert usuario.nome == "Nome B"
        assert usuario.avatar_url == "https://avatar.b"


async def test_callback_com_email_admin_cria_role_admin(
    client: AsyncClient,
    dados: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "oauth_admin_emails", "ADMIN@EXEMPLO.COM")
    monkeypatch.setattr(oauth, "trocar_codigo_por_token", AsyncMock(return_value="provider-token"))
    monkeypatch.setattr(
        oauth,
        "obter_perfil",
        AsyncMock(
            return_value=PerfilOAuth(
                "google", "sub-admin", "admin@exemplo.com", "Admin OAuth", None
            )
        ),
    )
    corpo_login, verifier = await _iniciar(client)
    resposta = await client.post(
        "/auth/oauth/google/callback",
        json={"code": "c", "state": corpo_login["state"], "code_verifier": verifier},
    )
    assert resposta.status_code == 200, resposta.text
    corpo = resposta.json()
    assert corpo["role"] == "ADMIN"
    assert corpo["barraca_id"] is None


async def test_callback_state_invalido_retorna_400_e_audita_falha(
    client: AsyncClient, dados: dict, session_factory
) -> None:
    verifier, _ = _verifier_e_challenge()
    resposta = await client.post(
        "/auth/oauth/google/callback",
        json={
            "code": "c",
            "state": "state-que-nao-existe-000000000000",
            "code_verifier": verifier,
        },
    )
    assert resposta.status_code == 400
    async with session_factory() as sessao:
        evento = (
            await sessao.execute(
                select(AuditLog).where(AuditLog.acao == "LOGIN_FALHA", AuditLog.sucesso.is_(False))
            )
        ).scalars().first()
        assert evento is not None
        assert "state" in evento.detalhes["motivo"].lower()


async def test_callback_state_expirado_retorna_400(
    client: AsyncClient, dados: dict, session_factory
) -> None:
    corpo_login, verifier = await _iniciar(client)
    async with session_factory() as sessao:
        estado = await sessao.get(OAuthState, corpo_login["state"])
        assert estado is not None
        estado.expira_em = utcnow() - timedelta(seconds=1)
        await sessao.commit()

    resposta = await client.post(
        "/auth/oauth/google/callback",
        json={"code": "c", "state": corpo_login["state"], "code_verifier": verifier},
    )
    assert resposta.status_code == 400


async def test_callback_pkce_incorreto_retorna_400(
    client: AsyncClient, dados: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    corpo_login, _ = await _iniciar(client)
    monkeypatch.setattr(oauth, "trocar_codigo_por_token", AsyncMock(return_value="nunca"))
    resposta = await client.post(
        "/auth/oauth/google/callback",
        json={
            "code": "c",
            "state": corpo_login["state"],
            "code_verifier": oauth.gerar_state(),  # challenge diferente
        },
    )
    assert resposta.status_code == 400
    assert "PKCE" in resposta.json()["detail"]


async def test_callback_redirect_divergente_retorna_400(
    client: AsyncClient, dados: dict
) -> None:
    corpo_login, verifier = await _iniciar(client)
    resposta = await client.post(
        "/auth/oauth/google/callback",
        json={
            "code": "c",
            "state": corpo_login["state"],
            "code_verifier": verifier,
            "redirect_uri": "https://outro.exemplo.com/",
        },
    )
    assert resposta.status_code == 400


async def test_callback_provider_error_retorna_502(
    client: AsyncClient, dados: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app.oauth import OAuthProviderError

    corpo_login, verifier = await _iniciar(client)
    monkeypatch.setattr(
        oauth,
        "trocar_codigo_por_token",
        AsyncMock(side_effect=OAuthProviderError("falha simulada")),
    )
    resposta = await client.post(
        "/auth/oauth/google/callback",
        json={"code": "c", "state": corpo_login["state"], "code_verifier": verifier},
    )
    assert resposta.status_code == 502


async def test_login_local_continua_retornando_claims_oauth_compatíveis(
    client: AsyncClient, dados: dict
) -> None:
    from tests.conftest import fazer_login

    corpo = await fazer_login(client, "barraca01", "barraca-teste-123")
    claims = jwt.decode(corpo["access_token"], TEST_JWT_SECRET, algorithms=["HS256"])
    assert claims["oauth_provider"] == "local"
    assert claims["auth_method"] == "password"
    assert claims["nome"] == "Barraca 01"


async def test_github_troca_token_e_normaliza_email_primario(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Cobre o HTTP real do provedor (MockTransport) e o fallback /user/emails."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            assert b"code=github-code" in request.content
            assert b"code_verifier=verifier-github" in request.content
            return httpx.Response(200, json={"access_token": "gh-token"})
        if request.url.path == "/user":
            return httpx.Response(
                200,
                json={
                    "id": 123456,
                    "login": "octocat",
                    "name": None,
                    "email": None,
                    "avatar_url": "https://avatars.example/octocat.png",
                },
            )
        if request.url.path == "/user/emails":
            return httpx.Response(
                200,
                json=[
                    {"email": "secundario@example.com", "primary": False, "verified": True},
                    {"email": "PRIMARIO@example.com", "primary": True, "verified": True},
                ],
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(handler)
    monkeypatch.setattr(settings, "oauth_github_token_url", "https://fake.local/token")
    monkeypatch.setattr(settings, "oauth_github_userinfo_url", "https://fake.local/user")
    monkeypatch.setattr(settings, "oauth_github_emails_url", "https://fake.local/user/emails")
    monkeypatch.setattr(
        oauth,
        "criar_cliente_http",
        lambda: httpx.AsyncClient(transport=transport),
    )

    token = await oauth.trocar_codigo_por_token(
        provider="github",
        code="github-code",
        code_verifier="verifier-github",
        redirect_uri=REDIRECT,
    )
    perfil = await oauth.obter_perfil(provider="github", access_token=token)

    assert token == "gh-token"
    assert perfil.sub == "123456"
    assert perfil.email == "primario@example.com"
    assert perfil.nome == "octocat"
    assert perfil.avatar_url == "https://avatars.example/octocat.png"
