"""Hierarquia v2: lojas, papel LOJA e isolamento cross-loja (issue #90)."""

from __future__ import annotations

import asyncio
import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import select

from app.models.entities import AuditLog, Barraca, Usuario
from app.security import hash_senha
from app.tenancy import LOJA_PADRAO_ID
from tests.conftest import SENHA_ADMIN, SENHA_BARRACA, autorizacao, fazer_login

pytestmark = pytest.mark.asyncio

SENHA_LOJA = "loja-teste-123"
INTERNAL_HEADERS = {"X-Internal-Audit-Token": "internal-audit-test"}


async def _headers_admin(client: AsyncClient) -> dict[str, str]:
    corpo = await fazer_login(client, "admin", SENHA_ADMIN)
    return autorizacao(corpo["access_token"])


async def _headers_barraca(client: AsyncClient) -> dict[str, str]:
    corpo = await fazer_login(client, "barraca01", SENHA_BARRACA)
    return autorizacao(corpo["access_token"])


async def _criar_loja(
    client: AsyncClient, headers: dict[str, str], *, slug: str, nome: str
) -> dict:
    resposta = await client.post(
        "/auth/admin/lojas", headers=headers, json={"nome": nome, "slug": slug}
    )
    assert resposta.status_code == 201, resposta.text
    return resposta.json()


async def _criar_operador_loja(
    session_factory, *, loja_id: uuid.UUID, login: str
) -> Usuario:
    async with session_factory() as sessao:
        usuario = Usuario(
            nome=f"Operador {login}",
            login=login,
            senha_hash=hash_senha(SENHA_LOJA),
            role="LOJA",
            barraca_id=None,
            loja_id=loja_id,
            oauth_provider="local",
            ativo=True,
        )
        sessao.add(usuario)
        await sessao.commit()
        return usuario


def _evento(
    *,
    acao: str,
    barraca_id: uuid.UUID | None = None,
    loja_id: uuid.UUID | None = None,
    role: str = "BARRACA",
) -> dict:
    return {
        "usuario_id": None,
        "actor_email": "operador@exemplo.com",
        "actor_nome": "Operador",
        "oauth_provider": "local",
        "role": role,
        "barraca_id": str(barraca_id) if barraca_id else None,
        "loja_id": str(loja_id) if loja_id else None,
        "servico_origem": "servico-pedidos",
        "acao": acao,
        "recurso_tipo": "pedido",
        "recurso_id": str(uuid.uuid4()),
        "detalhes": {},
        "correlation_id": str(uuid.uuid4()),
        "sucesso": True,
    }


# ---------------------------------------------------------------------------
# CRUD de lojas (ADMIN)
# ---------------------------------------------------------------------------


async def test_admin_cria_lista_e_atualiza_lojas(client: AsyncClient, dados: dict) -> None:
    headers = await _headers_admin(client)

    criada = await _criar_loja(client, headers, slug="loja-sul", nome="Loja Sul")
    assert criada["slug"] == "loja-sul"
    assert criada["ativa"] is True
    assert criada["total_barracas"] == 0

    duplicada = await client.post(
        "/auth/admin/lojas",
        headers=headers,
        json={"nome": "Outra Sul", "slug": "loja-sul"},
    )
    assert duplicada.status_code == 409

    listagem = await client.get("/auth/admin/lojas", headers=headers)
    assert listagem.status_code == 200
    por_slug = {loja["slug"]: loja for loja in listagem.json()}
    assert {"caixanamao-demo", "loja-sul"} <= set(por_slug)
    assert por_slug["caixanamao-demo"]["total_barracas"] == 3  # fixture: 3 barracas

    atualizada = await client.patch(
        f"/auth/admin/lojas/{criada['id']}",
        headers=headers,
        json={"nome": "Loja Sul Renomeada", "ativa": False},
    )
    assert atualizada.status_code == 200
    assert atualizada.json()["nome"] == "Loja Sul Renomeada"
    assert atualizada.json()["ativa"] is False

    vazia = await client.patch(
        f"/auth/admin/lojas/{criada['id']}", headers=headers, json={}
    )
    assert vazia.status_code == 422


async def test_corrida_criar_loja_com_mesmo_slug_responde_409(
    client: AsyncClient, dados: dict
) -> None:
    """Duas réplicas criando o mesmo slug ao mesmo tempo: 201 + 409 (nunca 500)."""
    headers = await _headers_admin(client)
    payload = {"nome": "Loja Corrida", "slug": "loja-corrida"}

    r1, r2 = await asyncio.gather(
        client.post("/auth/admin/lojas", headers=headers, json=payload),
        client.post("/auth/admin/lojas", headers=headers, json=payload),
    )

    assert sorted([r1.status_code, r2.status_code]) == [201, 409], (r1.text, r2.text)
    conflito = r1 if r1.status_code == 409 else r2
    assert "Slug" in conflito.json()["detail"]


async def test_corrida_criar_barraca_com_mesmo_login_responde_409(
    client: AsyncClient, dados: dict
) -> None:
    """Duas réplicas criando o mesmo login (ADMIN): 201 + 409 (nunca 500)."""
    headers = await _headers_admin(client)
    payload = {
        "nome": "Barraca Corrida",
        "login": "barracacorrida",
        "senha": "senha-corrida-123",
    }

    r1, r2 = await asyncio.gather(
        client.post("/auth/admin/barracas", headers=headers, json=payload),
        client.post("/auth/admin/barracas", headers=headers, json=payload),
    )

    assert sorted([r1.status_code, r2.status_code]) == [201, 409], (r1.text, r2.text)
    conflito = r1 if r1.status_code == 409 else r2
    assert "Login" in conflito.json()["detail"]


async def test_corrida_criar_barraca_por_loja_com_mesmo_login_responde_409(
    client: AsyncClient, session_factory, dados: dict
) -> None:
    """Mesma corrida no endpoint do papel LOJA: 201 + 409 (nunca 500)."""
    admin = await _headers_admin(client)
    loja = await _criar_loja(client, admin, slug="loja-corrida", nome="Loja Corrida")
    await _criar_operador_loja(
        session_factory, loja_id=uuid.UUID(loja["id"]), login="lojacorrida"
    )
    headers = autorizacao(
        (await fazer_login(client, "lojacorrida", SENHA_LOJA))["access_token"]
    )
    payload = {
        "nome": "Barraca Corrida",
        "login": "barracacorrida",
        "senha": "senha-corrida-123",
    }

    r1, r2 = await asyncio.gather(
        client.post("/auth/loja/barracas", headers=headers, json=payload),
        client.post("/auth/loja/barracas", headers=headers, json=payload),
    )

    assert sorted([r1.status_code, r2.status_code]) == [201, 409], (r1.text, r2.text)
    conflito = r1 if r1.status_code == 409 else r2
    assert "Login" in conflito.json()["detail"]


async def test_rotas_de_loja_isoladas_por_papel(
    client: AsyncClient, session_factory, dados: dict
) -> None:
    admin = await _headers_admin(client)
    loja = await _criar_loja(client, admin, slug="loja-a", nome="Loja A")
    await _criar_operador_loja(session_factory, loja_id=uuid.UUID(loja["id"]), login="lojaa")

    login_loja = await fazer_login(client, "lojaa", SENHA_LOJA)
    assert login_loja["role"] == "LOJA"
    assert login_loja["barraca_id"] is None
    assert login_loja["loja_id"] == loja["id"]
    assert login_loja["nome_loja"] == "Loja A"
    headers_loja = autorizacao(login_loja["access_token"])

    # LOJA não entra em rota de ADMIN; BARRACA não entra em rota de LOJA;
    # ADMIN não entra em rota de LOJA.
    assert (await client.get("/auth/admin/lojas", headers=headers_loja)).status_code == 403
    assert (
        await client.get("/auth/admin/lojas", headers=await _headers_barraca(client))
    ).status_code == 403
    assert (
        await client.get("/auth/loja/barracas", headers=await _headers_admin(client))
    ).status_code == 403
    assert (
        await client.get("/auth/loja/barracas", headers=await _headers_barraca(client))
    ).status_code == 403

    proprias = await client.get("/auth/loja/barracas", headers=headers_loja)
    assert proprias.status_code == 200
    assert proprias.json() == []

    perfil = await client.get("/auth/me", headers=headers_loja)
    assert perfil.status_code == 200
    assert perfil.json()["role"] == "LOJA"
    assert perfil.json()["loja_id"] == loja["id"]
    assert perfil.json()["nome_loja"] == "Loja A"


# ---------------------------------------------------------------------------
# Barracas dentro da loja
# ---------------------------------------------------------------------------


async def test_loja_so_lista_e_cria_barracas_da_propria_loja(
    client: AsyncClient, session_factory, dados: dict
) -> None:
    admin = await _headers_admin(client)
    loja_b = await _criar_loja(client, admin, slug="loja-b", nome="Loja B")
    await _criar_operador_loja(session_factory, loja_id=uuid.UUID(loja_b["id"]), login="lojab")
    headers_b = autorizacao(
        (await fazer_login(client, "lojab", SENHA_LOJA))["access_token"]
    )

    criada = await client.post(
        "/auth/loja/barracas",
        headers=headers_b,
        json={"nome": "Barraca B1", "login": "barracab1", "senha": "senha-b1-123"},
    )
    assert criada.status_code == 201, criada.text
    assert criada.json()["loja_id"] == loja_b["id"]

    # A credencial criada autentica e carrega loja + barraca corretas.
    login_b1 = await fazer_login(client, "barracab1", "senha-b1-123")
    assert login_b1["loja_id"] == loja_b["id"]
    assert login_b1["barraca_id"] == criada.json()["id"]

    listagem_b = await client.get("/auth/loja/barracas", headers=headers_b)
    assert listagem_b.status_code == 200
    assert [b["login"] for b in listagem_b.json()] == ["barracab1"]

    # LOJA A (padrão) não vê a barraca da loja B.
    loja_a = await _criar_operador_loja(
        session_factory, loja_id=LOJA_PADRAO_ID, login="lojapadrao"
    )
    headers_a = autorizacao(
        (await fazer_login(client, loja_a.login, SENHA_LOJA))["access_token"]
    )
    listagem_a = await client.get("/auth/loja/barracas", headers=headers_a)
    assert listagem_a.status_code == 200
    assert "barracab1" not in [b["login"] for b in listagem_a.json()]

    # Tentar criar em outra loja (pelo body) é 403, mesmo no próprio login.
    intrusa = await client.post(
        "/auth/loja/barracas",
        headers=headers_b,
        json={
            "nome": "Barraca Invasora",
            "login": "invasora",
            "senha": "senha-inv-123",
            "loja_id": str(LOJA_PADRAO_ID),
        },
    )
    assert intrusa.status_code == 403

    # Login duplicado continua 409.
    duplicada = await client.post(
        "/auth/loja/barracas",
        headers=headers_a,
        json={"nome": "Barraca 01 clone", "login": "barraca01", "senha": "senha-x-123"},
    )
    assert duplicada.status_code == 409


async def test_loja_nao_edita_barraca_de_outra_loja(
    client: AsyncClient, session_factory, dados: dict
) -> None:
    admin = await _headers_admin(client)
    loja_b = await _criar_loja(client, admin, slug="loja-b", nome="Loja B")
    await _criar_operador_loja(session_factory, loja_id=uuid.UUID(loja_b["id"]), login="lojab")
    headers_b = autorizacao(
        (await fazer_login(client, "lojab", SENHA_LOJA))["access_token"]
    )
    criada = await client.post(
        "/auth/loja/barracas",
        headers=headers_b,
        json={"nome": "Barraca B1", "login": "barracab1", "senha": "senha-b1-123"},
    )
    assert criada.status_code == 201, criada.text

    loja_a = await _criar_operador_loja(
        session_factory, loja_id=LOJA_PADRAO_ID, login="lojapadrao"
    )
    headers_a = autorizacao(
        (await fazer_login(client, loja_a.login, SENHA_LOJA))["access_token"]
    )

    # PATCH cross-loja: 403 e nada muda.
    cross = await client.patch(
        f"/auth/loja/barracas/{criada.json()['id']}",
        headers=headers_a,
        json={"nome": "Tomada", "ativa": False},
    )
    assert cross.status_code == 403
    admin_list = await client.get("/auth/admin/barracas", headers=admin)
    por_id = {b["id"]: b for b in admin_list.json()}
    assert por_id[criada.json()["id"]]["nome"] == "Barraca B1"
    assert por_id[criada.json()["id"]]["ativa"] is True

    # PATCH na própria loja funciona.
    proprio = await client.patch(
        f"/auth/loja/barracas/{criada.json()['id']}",
        headers=headers_b,
        json={"nome": "Barraca B1 Renomeada", "ativa": False},
    )
    assert proprio.status_code == 200
    assert proprio.json()["nome"] == "Barraca B1 Renomeada"
    assert proprio.json()["ativa"] is False

    inexistente = await client.patch(
        f"/auth/loja/barracas/{uuid.uuid4()}", headers=headers_b, json={"ativa": True}
    )
    assert inexistente.status_code == 404

    vazio = await client.patch(
        f"/auth/loja/barracas/{criada.json()['id']}", headers=headers_b, json={}
    )
    assert vazio.status_code == 422


# ---------------------------------------------------------------------------
# Auditoria escopada
# ---------------------------------------------------------------------------


async def test_loja_nao_le_auditoria_de_outra_loja(
    client: AsyncClient, session_factory, dados: dict
) -> None:
    admin = await _headers_admin(client)
    loja_b = await _criar_loja(client, admin, slug="loja-b", nome="Loja B")
    await _criar_operador_loja(session_factory, loja_id=uuid.UUID(loja_b["id"]), login="lojab")
    headers_b = autorizacao(
        (await fazer_login(client, "lojab", SENHA_LOJA))["access_token"]
    )
    barraca_b = await client.post(
        "/auth/loja/barracas",
        headers=headers_b,
        json={"nome": "Barraca B1", "login": "barracab1", "senha": "senha-b1-123"},
    )
    barraca_b_id = barraca_b.json()["id"]

    for evento in (
        _evento(acao="EVENTO_LOJA_A", barraca_id=dados["barraca01_id"]),
        _evento(acao="EVENTO_LOJA_B", barraca_id=uuid.UUID(barraca_b_id)),
        _evento(
            acao="EVENTO_ESCRITORIO_B",
            loja_id=uuid.UUID(loja_b["id"]),
            role="LOJA",
        ),
    ):
        resposta = await client.post(
            "/audit/events", headers=INTERNAL_HEADERS, json=evento
        )
        assert resposta.status_code == 201, resposta.text

    loja_a = await _criar_operador_loja(
        session_factory, loja_id=LOJA_PADRAO_ID, login="lojapadrao"
    )
    headers_a = autorizacao(
        (await fazer_login(client, loja_a.login, SENHA_LOJA))["access_token"]
    )

    visao_a = await client.get("/audit/acoes?limit=200", headers=headers_a)
    assert visao_a.status_code == 200
    acoes_a = {item["acao"] for item in visao_a.json()["itens"]}
    assert "EVENTO_LOJA_A" in acoes_a
    assert "EVENTO_LOJA_B" not in acoes_a
    assert "EVENTO_ESCRITORIO_B" not in acoes_a

    visao_b = await client.get("/audit/acoes?limit=200", headers=headers_b)
    assert visao_b.status_code == 200
    acoes_b = {item["acao"] for item in visao_b.json()["itens"]}
    assert "EVENTO_LOJA_B" in acoes_b
    assert "EVENTO_ESCRITORIO_B" in acoes_b
    assert "EVENTO_LOJA_A" not in acoes_b

    # Query params de outra loja são 403, não filtro silencioso.
    por_loja_alheia = await client.get(
        f"/audit/acoes?loja_id={loja_b['id']}", headers=headers_a
    )
    assert por_loja_alheia.status_code == 403
    por_barraca_alheia = await client.get(
        f"/audit/acoes?barraca_id={barraca_b_id}", headers=headers_a
    )
    assert por_barraca_alheia.status_code == 403

    # A própria barraca é permitida.
    propria = await client.get(
        f"/audit/acoes?barraca_id={dados['barraca01_id']}", headers=headers_a
    )
    assert propria.status_code == 200
    assert {item["barraca_id"] for item in propria.json()["itens"]} == {
        str(dados["barraca01_id"])
    }

    # ADMIN vê as duas lojas e pode filtrar explicitamente.
    visao_admin = await client.get("/audit/acoes?limit=200", headers=admin)
    acoes_admin = {item["acao"] for item in visao_admin.json()["itens"]}
    assert {"EVENTO_LOJA_A", "EVENTO_LOJA_B", "EVENTO_ESCRITORIO_B"} <= acoes_admin
    filtrada = await client.get(f"/audit/acoes?loja_id={loja_b['id']}", headers=admin)
    assert filtrada.status_code == 200
    acoes_filtradas = {item["acao"] for item in filtrada.json()["itens"]}
    assert "EVENTO_ESCRITORIO_B" in acoes_filtradas
    # Eventos das barracas da loja (gravados sem loja_id pelos serviços) entram
    # no filtro do ADMIN, igual ao escopo do papel LOJA.
    assert "EVENTO_LOJA_B" in acoes_filtradas
    assert "EVENTO_LOJA_A" not in acoes_filtradas


# ---------------------------------------------------------------------------
# Retrocompatibilidade e bloqueio
# ---------------------------------------------------------------------------


async def test_tokens_v1_continuam_validos(client: AsyncClient, dados: dict) -> None:
    """ADMIN e BARRACA da v1 seguem autenticando com loja_id derivado."""
    admin_me = await client.get("/auth/me", headers=await _headers_admin(client))
    assert admin_me.status_code == 200
    assert admin_me.json()["role"] == "ADMIN"
    assert admin_me.json()["loja_id"] is None

    headers = await _headers_barraca(client)
    perfil = await client.get("/auth/me", headers=headers)
    assert perfil.status_code == 200
    assert perfil.json()["role"] == "BARRACA"
    assert perfil.json()["loja_id"] == str(LOJA_PADRAO_ID)
    assert perfil.json()["nome_loja"] == "CaixaNaMão Demo"

    # A barraca continua escopada: barraca_id da query é ignorado (v1).
    eventos = await client.get(
        f"/audit/acoes?barraca_id={dados['barraca02_id']}", headers=headers
    )
    assert eventos.status_code == 200
    assert {
        item["barraca_id"] for item in eventos.json()["itens"] if item["barraca_id"]
    } <= {str(dados["barraca01_id"])}


async def test_loja_desativada_bloqueia_login_e_tokens(
    client: AsyncClient, session_factory, dados: dict
) -> None:
    admin = await _headers_admin(client)
    loja = await _criar_loja(client, admin, slug="loja-x", nome="Loja X")
    await _criar_operador_loja(session_factory, loja_id=uuid.UUID(loja["id"]), login="lojax")
    login = await fazer_login(client, "lojax", SENHA_LOJA)
    headers = autorizacao(login["access_token"])

    assert (await client.get("/auth/me", headers=headers)).status_code == 200

    desativada = await client.patch(
        f"/auth/admin/lojas/{loja['id']}", headers=admin, json={"ativa": False}
    )
    assert desativada.status_code == 200

    bloqueado = await client.post(
        "/auth/login", json={"login": "lojax", "senha": SENHA_LOJA}
    )
    assert bloqueado.status_code == 403
    assert (await client.get("/auth/me", headers=headers)).status_code == 403
    refresh = await client.post(
        "/auth/refresh", json={"refresh_token": login["refresh_token"]}
    )
    assert refresh.status_code == 401


async def test_barraca_de_loja_inativa_nao_autentica(
    client: AsyncClient, session_factory, dados: dict
) -> None:
    """Desativar a loja derruba também os operadores BARRACA dela."""
    admin = await _headers_admin(client)
    loja = await _criar_loja(client, admin, slug="loja-y", nome="Loja Y")
    await _criar_operador_loja(session_factory, loja_id=uuid.UUID(loja["id"]), login="lojay")
    headers_loja = autorizacao(
        (await fazer_login(client, "lojay", SENHA_LOJA))["access_token"]
    )
    criada = await client.post(
        "/auth/loja/barracas",
        headers=headers_loja,
        json={"nome": "Barraca Y1", "login": "barracay1", "senha": "senha-y1-123"},
    )
    assert criada.status_code == 201, criada.text
    login_y1 = await fazer_login(client, "barracay1", "senha-y1-123")

    desativada = await client.patch(
        f"/auth/admin/lojas/{loja['id']}", headers=admin, json={"ativa": False}
    )
    assert desativada.status_code == 200

    negado = await client.post(
        "/auth/login", json={"login": "barracay1", "senha": "senha-y1-123"}
    )
    assert negado.status_code == 403
    assert negado.json()["detail"] == "Acesso da loja desativado"

    perfil = await client.get(
        "/auth/me", headers=autorizacao(login_y1["access_token"])
    )
    assert perfil.status_code == 403

    # Refresh token da BARRACA também é revogado no bloqueio em lote...
    refresh_bloqueado = await client.post(
        "/auth/refresh", json={"refresh_token": login_y1["refresh_token"]}
    )
    assert refresh_bloqueado.status_code == 401

    # ...e continua inválido depois de a loja ser reativada (não "ressuscita").
    reativada = await client.patch(
        f"/auth/admin/lojas/{loja['id']}", headers=admin, json={"ativa": True}
    )
    assert reativada.status_code == 200
    refresh_revogado = await client.post(
        "/auth/refresh", json={"refresh_token": login_y1["refresh_token"]}
    )
    assert refresh_revogado.status_code == 401

    novo_login = await client.post(
        "/auth/login", json={"login": "barracay1", "senha": "senha-y1-123"}
    )
    assert novo_login.status_code == 200


async def test_refresh_token_registra_loja_id_da_barraca(
    client: AsyncClient, session_factory, dados: dict
) -> None:
    """REFRESH_TOKEN de operador BARRACA grava a loja derivada da barraca (não None)."""
    login = await fazer_login(client, "barraca01", SENHA_BARRACA)
    resposta = await client.post(
        "/auth/refresh", json={"refresh_token": login["refresh_token"]}
    )
    assert resposta.status_code == 200

    async with session_factory() as sessao:
        evento = (
            await sessao.execute(
                select(AuditLog)
                .where(AuditLog.acao == "REFRESH_TOKEN")
                .order_by(AuditLog.criado_em.desc())
                .limit(1)
            )
        ).scalars().first()

    assert evento is not None
    assert evento.loja_id == LOJA_PADRAO_ID
    assert evento.barraca_id == dados["barraca01_id"]


async def test_barracas_sem_loja_nao_existem_no_modelo(
    session_factory, dados: dict
) -> None:
    """Toda barraca criada carrega loja_id (schema NOT NULL desde a 0003)."""
    async with session_factory() as sessao:
        barracas = (await sessao.execute(select(Barraca))).scalars().all()
        assert barracas
        assert all(barraca.loja_id is not None for barraca in barracas)
