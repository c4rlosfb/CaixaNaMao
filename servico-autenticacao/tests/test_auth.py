"""Cobertura do serviço de autenticação: login, claims, refresh e /me."""

from __future__ import annotations

from datetime import timedelta

import jwt
from httpx import AsyncClient

from app.config import settings
from app.models.entities import RefreshToken
from app.security import hash_refresh_token
from app.utils import utcnow
from tests.conftest import (
    SENHA_ADMIN,
    SENHA_BARRACA,
    TEST_JWT_SECRET,
    autorizacao,
    fazer_login,
)

# ---------------------------------------------------------------------------
# Login e claims
# ---------------------------------------------------------------------------


async def test_login_barraca_retorna_role_e_barraca_id(client: AsyncClient, dados: dict) -> None:
    corpo = await fazer_login(client, "barraca01", SENHA_BARRACA)

    assert corpo["role"] == "BARRACA"
    assert corpo["barraca_id"] == str(dados["barraca01_id"])
    assert corpo["token_type"] == "bearer"
    assert corpo["expires_in"] == 15 * 60
    assert corpo["access_token"] and corpo["refresh_token"]

    payload = jwt.decode(corpo["access_token"], TEST_JWT_SECRET, algorithms=["HS256"])
    assert payload["sub"] == str(dados["user01_id"])
    assert payload["role"] == "BARRACA"
    assert payload["barraca_id"] == str(dados["barraca01_id"])
    for claim in ("exp", "iat", "jti"):
        assert claim in payload, f"claim {claim} ausente no JWT"
    assert len(payload["jti"]) == 36  # UUIDv4


async def test_login_admin_retorna_role_admin_sem_barraca(client: AsyncClient, dados: dict) -> None:
    corpo = await fazer_login(client, "admin", SENHA_ADMIN)

    assert corpo["role"] == "ADMIN"
    assert corpo["barraca_id"] is None

    payload = jwt.decode(corpo["access_token"], TEST_JWT_SECRET, algorithms=["HS256"])
    assert payload["role"] == "ADMIN"
    assert payload["barraca_id"] is None
    assert payload["sub"] == str(dados["admin_id"])


async def test_login_normaliza_maiusculas_do_login(client: AsyncClient, dados: dict) -> None:
    resposta = await client.post("/auth/login", json={"login": "  BARRACA01 ", "senha": SENHA_BARRACA})
    assert resposta.status_code == 200
    assert resposta.json()["role"] == "BARRACA"


async def test_login_senha_errada_e_login_inexistente_tem_mesma_resposta(
    client: AsyncClient, dados: dict
) -> None:
    senha_errada = await client.post(
        "/auth/login", json={"login": "barraca01", "senha": "senha-errada"}
    )
    login_inexistente = await client.post(
        "/auth/login", json={"login": "ninguem", "senha": "senha-errada"}
    )

    assert senha_errada.status_code == 401
    assert login_inexistente.status_code == 401
    assert senha_errada.json()["detail"] == login_inexistente.json()["detail"]


async def test_login_usuario_desativado_retorna_403(client: AsyncClient, dados: dict) -> None:
    resposta = await client.post("/auth/login", json={"login": "desativado", "senha": SENHA_BARRACA})
    assert resposta.status_code == 403
    assert resposta.json()["detail"] == "Usuário desativado"


async def test_login_barraca_inativa_retorna_403(client: AsyncClient, dados: dict) -> None:
    resposta = await client.post("/auth/login", json={"login": "barraca03", "senha": SENHA_BARRACA})
    assert resposta.status_code == 403
    assert resposta.json()["detail"] == "Acesso da barraca desativado"


async def test_resposta_de_login_nao_expoe_hash(client: AsyncClient, dados: dict) -> None:
    corpo = await fazer_login(client, "barraca01", SENHA_BARRACA)
    texto = str(corpo)
    assert "senha_hash" not in texto
    assert "$2b$" not in texto


# ---------------------------------------------------------------------------
# /auth/me
# ---------------------------------------------------------------------------


async def test_me_barraca_retorna_perfil_e_barraca(client: AsyncClient, dados: dict) -> None:
    corpo = await fazer_login(client, "barraca01", SENHA_BARRACA)
    resposta = await client.get("/auth/me", headers=autorizacao(corpo["access_token"]))

    assert resposta.status_code == 200
    perfil = resposta.json()
    assert perfil["login"] == "barraca01"
    assert perfil["role"] == "BARRACA"
    assert perfil["barraca_id"] == str(dados["barraca01_id"])
    assert perfil["barraca_nome"] == "Barraca 01"
    assert perfil["barraca_ativa"] is True
    assert perfil["ativo"] is True


async def test_me_admin_sem_barraca(client: AsyncClient, dados: dict) -> None:
    corpo = await fazer_login(client, "admin", SENHA_ADMIN)
    resposta = await client.get("/auth/me", headers=autorizacao(corpo["access_token"]))

    assert resposta.status_code == 200
    perfil = resposta.json()
    assert perfil["role"] == "ADMIN"
    assert perfil["barraca_id"] is None
    assert perfil["barraca_nome"] is None


async def test_me_sem_token_retorna_401(client: AsyncClient) -> None:
    resposta = await client.get("/auth/me")
    assert resposta.status_code == 401
    assert resposta.headers.get("www-authenticate") == "Bearer"


async def test_me_token_invalido_retorna_401(client: AsyncClient, dados: dict) -> None:
    resposta = await client.get("/auth/me", headers=autorizacao("token-que-nao-e-jwt"))
    assert resposta.status_code == 401


async def test_me_token_expirado_retorna_401(client: AsyncClient, dados: dict) -> None:
    corpo = await fazer_login(client, "barraca01", SENHA_BARRACA)
    expirado = jwt.decode(corpo["access_token"], TEST_JWT_SECRET, algorithms=["HS256"])
    expirado["exp"] = utcnow() - timedelta(seconds=5)
    token = jwt.encode(expirado, TEST_JWT_SECRET, algorithm="HS256")

    resposta = await client.get("/auth/me", headers=autorizacao(token))
    assert resposta.status_code == 401
    assert resposta.json()["detail"] == "Token expirado"


async def test_me_token_de_outro_secret_retorna_401(client: AsyncClient, dados: dict) -> None:
    token = jwt.encode({"sub": str(dados["user01_id"]), "role": "BARRACA"}, "outro-secret", algorithm="HS256")
    resposta = await client.get("/auth/me", headers=autorizacao(token))
    assert resposta.status_code == 401


async def test_me_token_com_role_divergente_do_banco_retorna_401(
    client: AsyncClient, dados: dict
) -> None:
    token = jwt.encode(
        {
            "sub": str(dados["user01_id"]),
            "role": "ADMIN",
            "barraca_id": None,
            "exp": utcnow() + timedelta(minutes=5),
            "iat": utcnow(),
            "jti": "00000000-0000-4000-8000-000000000000",
        },
        TEST_JWT_SECRET,
        algorithm="HS256",
    )
    resposta = await client.get("/auth/me", headers=autorizacao(token))
    assert resposta.status_code == 401


# ---------------------------------------------------------------------------
# Refresh
# ---------------------------------------------------------------------------


async def test_refresh_renova_access_token(client: AsyncClient, dados: dict) -> None:
    corpo = await fazer_login(client, "barraca01", SENHA_BARRACA)

    resposta = await client.post("/auth/refresh", json={"refresh_token": corpo["refresh_token"]})
    assert resposta.status_code == 200
    novo = resposta.json()
    assert novo["access_token"]
    assert novo["expires_in"] == 15 * 60

    perfil = await client.get("/auth/me", headers=autorizacao(novo["access_token"]))
    assert perfil.status_code == 200
    assert perfil.json()["login"] == "barraca01"


async def test_refresh_token_invalido_retorna_401(client: AsyncClient, dados: dict) -> None:
    resposta = await client.post("/auth/refresh", json={"refresh_token": "nao-existe"})
    assert resposta.status_code == 401


async def test_refresh_token_expirado_retorna_401(
    client: AsyncClient, dados: dict, session_factory
) -> None:
    token = "token-expirado-de-teste"
    async with session_factory() as sessao:
        sessao.add(
            RefreshToken(
                usuario_id=dados["user01_id"],
                token_hash=hash_refresh_token(token),
                expira_em=utcnow() - timedelta(minutes=1),
                revogado=False,
            )
        )
        await sessao.commit()

    resposta = await client.post("/auth/refresh", json={"refresh_token": token})
    assert resposta.status_code == 401


async def test_refresh_token_revogado_retorna_401(
    client: AsyncClient, dados: dict, session_factory
) -> None:
    token = "token-revogado-de-teste"
    async with session_factory() as sessao:
        sessao.add(
            RefreshToken(
                usuario_id=dados["user01_id"],
                token_hash=hash_refresh_token(token),
                expira_em=utcnow() + timedelta(days=1),
                revogado=True,
            )
        )
        await sessao.commit()

    resposta = await client.post("/auth/refresh", json={"refresh_token": token})
    assert resposta.status_code == 401


async def test_refresh_apos_desativar_barraca_retorna_403(
    client: AsyncClient, dados: dict, session_factory
) -> None:
    corpo = await fazer_login(client, "barraca01", SENHA_BARRACA)

    from app.models.entities import Barraca

    async with session_factory() as sessao:
        barraca = await sessao.get(Barraca, dados["barraca01_id"])
        barraca.ativa = False
        await sessao.commit()

    resposta = await client.post("/auth/refresh", json={"refresh_token": corpo["refresh_token"]})
    assert resposta.status_code == 403


# ---------------------------------------------------------------------------
# CORS e correlação (ADR-006)
# ---------------------------------------------------------------------------


async def test_preflight_cors_da_origem_do_pwa_passa(client: AsyncClient) -> None:
    resposta = await client.options(
        "/auth/login",
        headers={
            "Origin": "https://pwa.exemplo.com",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": "content-type,x-correlation-id",
        },
    )
    assert resposta.status_code == 200
    assert resposta.headers["access-control-allow-origin"] == "https://pwa.exemplo.com"


async def test_preflight_cors_de_origem_nao_listada_e_bloqueado(client: AsyncClient) -> None:
    resposta = await client.options(
        "/auth/login",
        headers={
            "Origin": "https://malicioso.exemplo.com",
            "Access-Control-Request-Method": "POST",
        },
    )
    assert resposta.status_code == 400
    assert "access-control-allow-origin" not in resposta.headers


async def test_preflight_cors_aceita_headers_do_pwa_e_idempotencia(client: AsyncClient) -> None:
    """Regressão da issue #18: o PWA envia X-Terminal-ID e Idempotency-Key no preflight."""
    resposta = await client.options(
        "/auth/login",
        headers={
            "Origin": "https://pwa.exemplo.com",
            "Access-Control-Request-Method": "POST",
            "Access-Control-Request-Headers": (
                "authorization,content-type,x-correlation-id,idempotency-key,x-terminal-id"
            ),
        },
    )
    assert resposta.status_code == 200
    permitidos = resposta.headers["access-control-allow-headers"].lower()
    assert "x-terminal-id" in permitidos
    assert "idempotency-key" in permitidos


async def test_headers_de_correlacao_sao_devolvidos(client: AsyncClient) -> None:
    import socket

    corr = "11111111-1111-4111-8111-111111111111"
    req = "22222222-2222-4222-8222-222222222222"
    resposta = await client.get("/health", headers={"X-Correlation-ID": corr, "X-Request-ID": req})

    assert resposta.status_code == 200
    assert resposta.headers["x-correlation-id"] == corr
    assert resposta.headers["x-request-id"] == req
    assert resposta.headers["x-instance-id"] == socket.gethostname()
    assert resposta.json()["instance_id"] == socket.gethostname()


async def test_login_usa_cors_configurado_por_env(client: AsyncClient, dados: dict) -> None:
    """A origem do PWA precisa estar listada em CORS_ALLOWED_ORIGINS."""
    assert "https://pwa.exemplo.com" in settings.cors_origins_list
