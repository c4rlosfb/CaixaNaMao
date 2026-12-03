"""Cobertura do Login Mestre: RBAC e CRUD de barracas/credenciais."""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient

from tests.conftest import SENHA_ADMIN, SENHA_BARRACA, autorizacao, fazer_login


async def _headers_admin(client: AsyncClient) -> dict[str, str]:
    corpo = await fazer_login(client, "admin", SENHA_ADMIN)
    return autorizacao(corpo["access_token"])


async def _headers_barraca(client: AsyncClient) -> dict[str, str]:
    corpo = await fazer_login(client, "barraca01", SENHA_BARRACA)
    return autorizacao(corpo["access_token"])


# ---------------------------------------------------------------------------
# RBAC
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("metodo", "caminho", "corpo"),
    [
        ("post", "/auth/admin/barracas", {"nome": "Nova", "login": "nova", "senha": "senha-12345"}),
        ("get", "/auth/admin/barracas", None),
        ("patch", f"/auth/admin/barracas/{uuid.uuid4()}/status", {"ativa": False}),
        ("post", f"/auth/admin/barracas/{uuid.uuid4()}/reset-senha", {"senha_nova": "nova-senha-1"}),
    ],
)
async def test_barraca_recebe_403_em_todas_as_rotas_admin(
    client: AsyncClient, dados: dict, metodo: str, caminho: str, corpo: dict | None
) -> None:
    headers = await _headers_barraca(client)
    kwargs = {"headers": headers}
    if corpo is not None:
        kwargs["json"] = corpo
    resposta = await getattr(client, metodo)(caminho, **kwargs)

    assert resposta.status_code == 403, resposta.text


async def test_rota_admin_sem_token_retorna_401(client: AsyncClient) -> None:
    resposta = await client.get("/auth/admin/barracas")
    assert resposta.status_code == 401


# ---------------------------------------------------------------------------
# Criar / listar
# ---------------------------------------------------------------------------


async def test_admin_cria_barraca_e_credencial_funciona(client: AsyncClient, dados: dict) -> None:
    headers = await _headers_admin(client)
    resposta = await client.post(
        "/auth/admin/barracas",
        headers=headers,
        json={"nome": "Barraca 04 - Nova", "login": "barraca04", "senha": "senha-nova-123"},
    )

    assert resposta.status_code == 201, resposta.text
    criada = resposta.json()
    assert criada["nome"] == "Barraca 04 - Nova"
    assert criada["ativa"] is True
    assert criada["login"] == "barraca04"
    assert "senha" not in str(criada) and "hash" not in str(criada)

    # A credencial criada autentica e carrega o tenant certo no JWT.
    login = await fazer_login(client, "barraca04", "senha-nova-123")
    assert login["role"] == "BARRACA"
    assert login["barraca_id"] == criada["id"]

    perfil = await client.get("/auth/me", headers=autorizacao(login["access_token"]))
    assert perfil.status_code == 200
    assert perfil.json()["barraca_nome"] == "Barraca 04 - Nova"


async def test_admin_cria_barraca_com_login_duplicado_retorna_409(
    client: AsyncClient, dados: dict
) -> None:
    headers = await _headers_admin(client)
    resposta = await client.post(
        "/auth/admin/barracas",
        headers=headers,
        json={"nome": "Outra", "login": "barraca01", "senha": "senha-nova-123"},
    )

    assert resposta.status_code == 409
    assert "Login já utilizado" in resposta.json()["detail"]


async def test_admin_cria_barraca_com_senha_curta_retorna_422(
    client: AsyncClient, dados: dict
) -> None:
    headers = await _headers_admin(client)
    resposta = await client.post(
        "/auth/admin/barracas",
        headers=headers,
        json={"nome": "Barraca X", "login": "barracax", "senha": "curta"},
    )
    assert resposta.status_code == 422


async def test_admin_lista_barracas_com_status_e_login(client: AsyncClient, dados: dict) -> None:
    headers = await _headers_admin(client)
    resposta = await client.get("/auth/admin/barracas", headers=headers)

    assert resposta.status_code == 200
    barracas = resposta.json()
    assert len(barracas) == 3  # as três criadas na fixture
    por_login = {b["login"]: b for b in barracas}
    assert por_login["barraca01"]["ativa"] is True
    assert por_login["barraca03"]["ativa"] is False
    assert all("id" in b and "nome" in b for b in barracas)


# ---------------------------------------------------------------------------
# Status (ativa/inativa)
# ---------------------------------------------------------------------------


async def test_admin_desativa_e_reativa_acesso_da_barraca(client: AsyncClient, dados: dict) -> None:
    headers = await _headers_admin(client)

    desativar = await client.patch(
        f"/auth/admin/barracas/{dados['barraca01_id']}/status",
        headers=headers,
        json={"ativa": False},
    )
    assert desativar.status_code == 200
    assert desativar.json()["ativa"] is False

    bloqueado = await client.post(
        "/auth/login", json={"login": "barraca01", "senha": SENHA_BARRACA}
    )
    assert bloqueado.status_code == 403

    reativar = await client.patch(
        f"/auth/admin/barracas/{dados['barraca01_id']}/status",
        headers=headers,
        json={"ativa": True},
    )
    assert reativar.status_code == 200

    liberado = await fazer_login(client, "barraca01", SENHA_BARRACA)
    assert liberado["role"] == "BARRACA"


async def test_desativar_barraca_revoga_refresh_tokens(client: AsyncClient, dados: dict) -> None:
    headers = await _headers_admin(client)
    login = await fazer_login(client, "barraca01", SENHA_BARRACA)

    await client.patch(
        f"/auth/admin/barracas/{dados['barraca01_id']}/status",
        headers=headers,
        json={"ativa": False},
    )

    resposta = await client.post("/auth/refresh", json={"refresh_token": login["refresh_token"]})
    assert resposta.status_code == 401


async def test_status_de_barraca_inexistente_retorna_404(client: AsyncClient, dados: dict) -> None:
    headers = await _headers_admin(client)
    resposta = await client.patch(
        f"/auth/admin/barracas/{uuid.uuid4()}/status", headers=headers, json={"ativa": False}
    )
    assert resposta.status_code == 404


# ---------------------------------------------------------------------------
# Reset de senha
# ---------------------------------------------------------------------------


async def test_reset_senha_troca_credencial_e_revoga_refresh(client: AsyncClient, dados: dict) -> None:
    headers = await _headers_admin(client)
    login_antigo = await fazer_login(client, "barraca01", SENHA_BARRACA)

    resposta = await client.post(
        f"/auth/admin/barracas/{dados['barraca01_id']}/reset-senha",
        headers=headers,
        json={"senha_nova": "senha-renovada-1"},
    )
    assert resposta.status_code == 200
    assert "redefinida" in resposta.json()["mensagem"]

    antiga = await client.post("/auth/login", json={"login": "barraca01", "senha": SENHA_BARRACA})
    assert antiga.status_code == 401

    nova = await fazer_login(client, "barraca01", "senha-renovada-1")
    assert nova["role"] == "BARRACA"

    refresh_revogado = await client.post(
        "/auth/refresh", json={"refresh_token": login_antigo["refresh_token"]}
    )
    assert refresh_revogado.status_code == 401


async def test_reset_senha_de_barraca_inexistente_retorna_404(client: AsyncClient, dados: dict) -> None:
    headers = await _headers_admin(client)
    resposta = await client.post(
        f"/auth/admin/barracas/{uuid.uuid4()}/reset-senha",
        headers=headers,
        json={"senha_nova": "senha-renovada-1"},
    )
    assert resposta.status_code == 404
