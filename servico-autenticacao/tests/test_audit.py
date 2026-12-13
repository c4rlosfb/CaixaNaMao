"""Testes da trilha de auditoria append-only e do RBAC de consulta (issue #62)."""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from app.config import settings
from app.models.entities import AuditLog, Usuario
from tests.conftest import SENHA_ADMIN, SENHA_BARRACA, autorizacao, fazer_login

pytestmark = pytest.mark.asyncio

INTERNAL_HEADERS = {"X-Internal-Audit-Token": "internal-audit-test"}


async def _admin_headers(client: AsyncClient) -> dict[str, str]:
    corpo = await fazer_login(client, "admin", SENHA_ADMIN)
    return autorizacao(corpo["access_token"])


async def _barraca_headers(client: AsyncClient) -> dict[str, str]:
    corpo = await fazer_login(client, "barraca01", SENHA_BARRACA)
    return autorizacao(corpo["access_token"])


def _evento(
    *,
    usuario_id: uuid.UUID | None,
    barraca_id: uuid.UUID | None,
    acao: str = "PEDIDO_CRIADO",
    servico: str = "servico-pedidos",
    sucesso: bool = True,
    correlation_id: uuid.UUID | None = None,
) -> dict:
    return {
        "usuario_id": str(usuario_id) if usuario_id else None,
        "actor_email": "vendedor@exemplo.com",
        "actor_nome": "Vendedor",
        "oauth_provider": "google",
        "role": "BARRACA",
        "barraca_id": str(barraca_id) if barraca_id else None,
        "terminal_id": str(uuid.uuid4()),
        "servico_origem": servico,
        "acao": acao,
        "recurso_tipo": "pedido",
        "recurso_id": str(uuid.uuid4()),
        "detalhes": {"total": "11.00", "itens": 2},
        "correlation_id": str(correlation_id or uuid.uuid4()),
        "sucesso": sucesso,
    }


async def test_listagem_usa_sessao_de_leitura(
    client: AsyncClient, session_factory, dados: dict
) -> None:
    """A listagem de auditoria consome a dependência de leitura da réplica (#96)."""
    from app.db import get_read_session
    from app.main import app

    usada = {"valor": False}

    async def _leitura():
        usada["valor"] = True
        async with session_factory() as sessao:
            yield sessao

    app.dependency_overrides[get_read_session] = _leitura
    headers = await _admin_headers(client)
    resposta = await client.get("/audit/acoes", headers=headers)

    assert resposta.status_code == 200
    assert usada["valor"] is True


async def test_ingestao_exige_token_interno(client: AsyncClient, dados: dict) -> None:
    body = _evento(usuario_id=dados["user01_id"], barraca_id=dados["barraca01_id"])

    sem_token = await client.post("/audit/events", json=body)
    token_errado = await client.post(
        "/audit/events", json=body, headers={"X-Internal-Audit-Token": "errado"}
    )
    correto = await client.post("/audit/events", json=body, headers=INTERNAL_HEADERS)

    assert sem_token.status_code == 401
    assert token_errado.status_code == 401
    assert correto.status_code == 201, correto.text
    assert correto.json()["sucesso"] is True


async def test_ingestao_aceita_provider_local(client: AsyncClient, dados: dict) -> None:
    body = _evento(usuario_id=dados["user01_id"], barraca_id=dados["barraca01_id"])
    body["oauth_provider"] = "local"
    resposta = await client.post("/audit/events", json=body, headers=INTERNAL_HEADERS)
    assert resposta.status_code == 201, resposta.text


async def test_ingestao_recusa_usuario_inexistente(client: AsyncClient, dados: dict) -> None:
    body = _evento(usuario_id=uuid.uuid4(), barraca_id=dados["barraca01_id"])
    resposta = await client.post("/audit/events", json=body, headers=INTERNAL_HEADERS)
    assert resposta.status_code == 422


async def test_auditoria_interna_nao_configurada_retorna_503(
    client: AsyncClient, dados: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "internal_audit_token", "")
    resposta = await client.post(
        "/audit/events",
        json=_evento(usuario_id=dados["user01_id"], barraca_id=dados["barraca01_id"]),
        headers=INTERNAL_HEADERS,
    )
    assert resposta.status_code == 503


async def test_admin_ve_eventos_de_todas_as_barracas_e_filtros(
    client: AsyncClient, dados: dict
) -> None:
    await _barraca_headers(client)  # gera LOGIN_LOCAL, mas não interfere nos filtros

    corr = uuid.uuid4()
    b1 = _evento(
        usuario_id=dados["user01_id"],
        barraca_id=dados["barraca01_id"],
        acao="SYNC_OFFLINE",
        correlation_id=corr,
    )
    b2 = _evento(
        usuario_id=dados["user02_id"],
        barraca_id=dados["barraca02_id"],
        acao="COTA_REVOGADA_ADMIN",
        servico="servico-estoque",
        sucesso=False,
    )
    assert (await client.post("/audit/events", json=b1, headers=INTERNAL_HEADERS)).status_code == 201
    assert (await client.post("/audit/events", json=b2, headers=INTERNAL_HEADERS)).status_code == 201

    headers = await _admin_headers(client)
    resposta = await client.get("/audit/acoes", headers=headers)
    assert resposta.status_code == 200, resposta.text
    corpo = resposta.json()
    assert corpo["total"] >= 2
    assert "itens" in corpo
    acoes = {item["acao"] for item in corpo["itens"]}
    assert {"SYNC_OFFLINE", "COTA_REVOGADA_ADMIN", "LOGIN_LOCAL"} <= acoes

    por_corr = await client.get(
        f"/audit/acoes?correlation_id={corr}", headers=headers
    )
    assert por_corr.status_code == 200
    assert por_corr.json()["total"] == 1
    item = por_corr.json()["itens"][0]
    assert item["acao"] == "SYNC_OFFLINE"
    assert item["status"] == "OK"
    assert item["recurso"].startswith("pedido:")

    falhas = await client.get("/audit/acoes?acao=COTA_REVOGADA_ADMIN", headers=headers)
    assert falhas.status_code == 200
    assert falhas.json()["itens"][0]["sucesso"] is False
    assert falhas.json()["itens"][0]["status"] == "FALHA"


async def test_barraca_so_ve_eventos_do_proprio_tenant_mesmo_tentando_filtrar_outro(
    client: AsyncClient, dados: dict
) -> None:
    b1 = _evento(usuario_id=dados["user01_id"], barraca_id=dados["barraca01_id"], acao="PEDIDO_CRIADO")
    b2 = _evento(usuario_id=dados["user02_id"], barraca_id=dados["barraca02_id"], acao="COTA_ALOCADA")
    await client.post("/audit/events", json=b1, headers=INTERNAL_HEADERS)
    await client.post("/audit/events", json=b2, headers=INTERNAL_HEADERS)

    headers = await _barraca_headers(client)
    resposta = await client.get(
        f"/audit/acoes?barraca_id={dados['barraca02_id']}", headers=headers
    )
    assert resposta.status_code == 200, resposta.text
    itens = resposta.json()["itens"]
    assert itens
    assert all(item["barraca_id"] == str(dados["barraca01_id"]) for item in itens)
    assert all(item["acao"] != "COTA_ALOCADA" for item in itens)


async def test_acoes_de_login_refresh_e_admin_sao_auditadas(
    client: AsyncClient, dados: dict
) -> None:
    # LOGIN_LOCAL + LOGIN_FALHA + REFRESH_TOKEN
    login = await fazer_login(client, "barraca01", SENHA_BARRACA)
    await client.post("/auth/login", json={"login": "barraca01", "senha": "senha-errada"})
    await client.post("/auth/refresh", json={"refresh_token": login["refresh_token"]})

    headers = await _admin_headers(client)
    acoes = await client.get("/audit/acoes?limit=100", headers=headers)
    assert acoes.status_code == 200
    nomes = [item["acao"] for item in acoes.json()["itens"]]
    assert "LOGIN_LOCAL" in nomes
    assert "LOGIN_FALHA" in nomes
    assert "REFRESH_TOKEN" in nomes

    # Ações administrativas
    criada = await client.post(
        "/auth/admin/barracas",
        headers=headers,
        json={"nome": "Barraca Auditada", "login": "barracaauditada", "senha": "senha-auditada-1"},
    )
    assert criada.status_code == 201, criada.text
    barraca_id = criada.json()["id"]

    status = await client.patch(
        f"/auth/admin/barracas/{barraca_id}/status",
        headers=headers,
        json={"ativa": False},
    )
    assert status.status_code == 200
    reset = await client.post(
        f"/auth/admin/barracas/{barraca_id}/reset-senha",
        headers=headers,
        json={"senha_nova": "senha-nova-auditada"},
    )
    assert reset.status_code == 200

    depois = await client.get("/audit/acoes?limit=100", headers=headers)
    nomes = [item["acao"] for item in depois.json()["itens"]]
    for esperada in ("BARRACA_CRIADA", "BARRACA_STATUS_ALTERADO", "BARRACA_SENHA_RESETADA"):
        assert esperada in nomes, esperada
    assert "senha-auditada-1" not in depois.text
    assert "senha-nova-auditada" not in depois.text


async def test_audit_log_e_append_only_na_orm(session_factory, dados: dict) -> None:
    async with session_factory() as sessao:
        evento = AuditLog(
            usuario_id=dados["user01_id"],
            servico_origem="servico-autenticacao",
            acao="LOGIN_LOCAL",
            detalhes={},
        )
        sessao.add(evento)
        await sessao.commit()
        evento.acao = "ALTERADO"
        with pytest.raises(ValueError, match="append-only"):
            await sessao.commit()
        await sessao.rollback()


async def test_consulta_exige_jwt(client: AsyncClient) -> None:
    resposta = await client.get("/audit/acoes")
    assert resposta.status_code == 401


async def test_consulta_paginacao_e_ordenacao(client: AsyncClient, dados: dict) -> None:
    for i in range(3):
        body = _evento(
            usuario_id=dados["user01_id"],
            barraca_id=dados["barraca01_id"],
            acao=f"ACAO_{i}",
        )
        resposta = await client.post("/audit/events", json=body, headers=INTERNAL_HEADERS)
        assert resposta.status_code == 201

    headers = await _admin_headers(client)
    pagina = await client.get("/audit/acoes?limit=2&offset=0", headers=headers)
    assert pagina.status_code == 200
    assert len(pagina.json()["itens"]) == 2
    assert pagina.json()["total"] >= 3

    segunda = await client.get("/audit/acoes?limit=2&offset=2", headers=headers)
    assert segunda.status_code == 200
    assert segunda.json()["offset"] == 2
    primeira_ids = {i["id"] for i in pagina.json()["itens"]}
    segunda_ids = {i["id"] for i in segunda.json()["itens"]}
    assert primeira_ids.isdisjoint(segunda_ids)


async def test_count_de_usuarios_nao_foi_afetado_pela_auditoria(
    client: AsyncClient, dados: dict, session_factory
) -> None:
    await fazer_login(client, "barraca01", SENHA_BARRACA)
    async with session_factory() as sessao:
        total = await sessao.scalar(select(func.count()).select_from(Usuario))
        assert total == 5
        logs = await sessao.scalar(select(func.count()).select_from(AuditLog))
        assert logs >= 1
