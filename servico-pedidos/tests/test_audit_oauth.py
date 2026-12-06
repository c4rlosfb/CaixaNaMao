"""Testes da Issue #63 — Identidade OAuth no JWT, Propagação gRPC e Auditoria Resiliente."""

from __future__ import annotations

import json
import logging
import uuid

import httpx
import pytest
from httpx import AsyncClient

from app.auth.jwt import TokenPayload, decode_token
from app.clients.audit_client import (
    AuditClient,
    aguardar_auditorias,
    get_audit_client,
    sanitizar_detalhes,
)
from app.config import settings
from app.main import app
from app.telemetry import (
    ACTOR_EMAIL_HEADER,
    ACTOR_ID_HEADER,
    OAUTH_PROVIDER_HEADER,
    CorrelationLogFilter,
    actor_scope,
    correlation_scope,
    obter_metadados_grpc,
)
from app.tenancy import BARRACA_01_ID
from tests.conftest import TEST_JWT_SECRET, make_test_token

COXINHA_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")


# ---------------------------------------------------------------------------
# 1. Extração de claims OAuth no JWT e fallback retrocompatível
# ---------------------------------------------------------------------------


def test_decode_token_extrai_claims_oauth_e_fallback_local(monkeypatch) -> None:
    monkeypatch.setattr(settings, "jwt_secret", TEST_JWT_SECRET, raising=True)
    uid = uuid.uuid4()

    token_oauth = make_test_token(
        vendedor_id=uid,
        role="BARRACA",
        barraca_id=BARRACA_01_ID,
        email="operador@gmail.com",
        nome="Carlos Operador",
        oauth_provider="google",
        auth_method="oauth2",
    )
    payload_oauth = decode_token(token_oauth)
    assert payload_oauth.vendedor_id == uid
    assert payload_oauth.actor_email == "operador@gmail.com"
    assert payload_oauth.actor_nome == "Carlos Operador"
    assert payload_oauth.oauth_provider == "google"
    assert payload_oauth.auth_method == "oauth2"
    assert payload_oauth.actor_label == "operador@gmail.com"

    # Token sem claims OAuth mantém fallback seguro `local` / `password`
    token_local = make_test_token(vendedor_id=uid, role="BARRACA", barraca_id=BARRACA_01_ID)
    payload_local = decode_token(token_local)
    assert payload_local.actor_email is None
    assert payload_local.oauth_provider == "local"
    assert payload_local.auth_method == "password"
    assert payload_local.actor_label == str(uid)


# ---------------------------------------------------------------------------
# 2. Propagação de identidade do ator nos logs e metadados gRPC
# ---------------------------------------------------------------------------


def test_telemetria_propaga_ator_em_logs_e_metadados_grpc() -> None:
    cid = str(uuid.uuid4())
    rid = str(uuid.uuid4())
    uid = str(uuid.uuid4())
    filtro = CorrelationLogFilter()
    rec = logging.LogRecord("t", logging.INFO, __file__, 1, "ok", (), None)

    with (
        correlation_scope(correlation_id=cid, request_id=rid),
        actor_scope(actor_id=uid, actor_email="ana@github.dev", oauth_provider="github"),
    ):
        filtro.filter(rec)
        assert rec.actor == "ana@github.dev"

        metas = dict(obter_metadados_grpc())
        assert metas[ACTOR_ID_HEADER] == uid
        assert metas[ACTOR_EMAIL_HEADER] == "ana@github.dev"
        assert metas[OAUTH_PROVIDER_HEADER] == "github"


def test_sanitizar_detalhes_remove_chaves_sensiveis_recursivamente() -> None:
    bruto = {
        "total": "10.00",
        "authorization": "Bearer segredo",
        "access_token": "jwt-xyz",
        "aninhado": {"senha": "123", "ok": True},
        "lista": [{"client_secret": "shh", "item_id": "1"}],
    }
    limpo = sanitizar_detalhes(bruto)
    assert limpo == {
        "total": "10.00",
        "aninhado": {"ok": True},
        "lista": [{"item_id": "1"}],
    }


# ---------------------------------------------------------------------------
# 3. Instrumentação das 6 rotas mutáveis + correlação preservada
# ---------------------------------------------------------------------------


async def test_todas_rotas_mutaveis_emitem_auditoria_com_identidade_oauth(
    client: AsyncClient,
) -> None:
    capturados: list[tuple[dict[str, str], dict]] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        capturados.append((dict(request.headers), json.loads(request.content.decode("utf-8"))))
        return httpx.Response(201, json={"id": str(uuid.uuid4()), "sucesso": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_mock:
        audit_real = AuditClient(
            base_url="http://auth-interno:8001",
            internal_token="token-interno-seguro",
            timeout_segundos=2.0,
            http_client=http_mock,
        )
        app.dependency_overrides[get_audit_client] = lambda: audit_real

        operador_id = uuid.uuid4()
        admin_id = uuid.uuid4()
        terminal_id = uuid.uuid4()
        corr_id = str(uuid.uuid4())

        tok_op = make_test_token(
            vendedor_id=operador_id,
            role="BARRACA",
            barraca_id=BARRACA_01_ID,
            email="vendedor@google.com",
            nome="Vendedor OAuth",
            oauth_provider="google",
            auth_method="oauth2",
        )
        tok_admin = make_test_token(
            vendedor_id=admin_id,
            role="ADMIN",
            barraca_id=None,
            email="admin@github.com",
            nome="Admin OAuth",
            oauth_provider="github",
            auth_method="oauth2",
        )
        headers_op = {
            "Authorization": f"Bearer {tok_op}",
            "X-Correlation-ID": corr_id,
            "X-Terminal-ID": str(terminal_id),
        }
        headers_admin = {
            "Authorization": f"Bearer {tok_admin}",
            "X-Correlation-ID": corr_id,
        }

        # 1. POST /pedidos -> PEDIDO_CRIADO
        r_criar = await client.post(
            "/pedidos",
            json={
                "itens": [
                    {"item_id": str(COXINHA_ID), "quantidade": 1, "preco_unitario": "5.50"}
                ]
            },
            headers=headers_op,
        )
        assert r_criar.status_code == 201
        pedido_id = r_criar.json()["id"]

        # 2. PATCH /pedidos/{id}/cancelar -> PEDIDO_CANCELADO
        r_cancel = await client.patch(f"/pedidos/{pedido_id}/cancelar", headers=headers_op)
        assert r_cancel.status_code == 200

        # 3. POST /pedidos/sincronizar-offline -> SYNC_OFFLINE
        r_sync = await client.post(
            "/pedidos/sincronizar-offline",
            json={
                "terminal_id": str(terminal_id),
                "vendas": [
                    {
                        "pedido_id": str(uuid.uuid4()),
                        "criado_em_offline": "2026-12-06T12:00:00Z",
                        "itens": [
                            {"item_id": str(COXINHA_ID), "quantidade": 2, "preco_unitario": "5.50"}
                        ],
                    }
                ],
            },
            headers=headers_op,
        )
        assert r_sync.status_code == 200

        # 4. POST /estoque/cotas/alocar -> COTA_ALOCADA
        r_alocar = await client.post(
            "/estoque/cotas/alocar",
            json={
                "terminal_id": str(terminal_id),
                "itens": [{"item_id": str(COXINHA_ID), "quantidade": 5}],
            },
            headers=headers_op,
        )
        assert r_alocar.status_code == 200

        # 5. POST /estoque/cotas/devolver -> COTA_DEVOLVIDA
        r_devolver = await client.post(
            "/estoque/cotas/devolver",
            json={"terminal_id": str(terminal_id), "itens": []},
            headers=headers_op,
        )
        assert r_devolver.status_code == 200

        # 6. POST /admin/barracas/{id}/cotas/{terminal_id}/revogar -> COTA_REVOGADA_ADMIN
        r_revogar = await client.post(
            f"/admin/barracas/{BARRACA_01_ID}/cotas/{terminal_id}/revogar",
            headers=headers_admin,
        )
        assert r_revogar.status_code == 200

        await aguardar_auditorias()

    acoes = [body["acao"] for _, body in capturados]
    assert acoes == [
        "PEDIDO_CRIADO",
        "PEDIDO_CANCELADO",
        "SYNC_OFFLINE",
        "COTA_ALOCADA",
        "COTA_DEVOLVIDA",
        "COTA_REVOGADA_ADMIN",
    ]

    for headers_enviados, body in capturados:
        assert headers_enviados["x-internal-audit-token"] == "token-interno-seguro"
        assert headers_enviados["x-correlation-id"] == corr_id
        assert body["correlation_id"] == corr_id
        assert body["servico_origem"] == "servico-pedidos"
        assert body["barraca_id"] == str(BARRACA_01_ID)

    # Verifica identidade OAuth da venda e do ADMIN na revogação
    assert capturados[0][1]["usuario_id"] == str(operador_id)
    assert capturados[0][1]["actor_email"] == "vendedor@google.com"
    assert capturados[0][1]["oauth_provider"] == "google"
    assert capturados[0][1]["terminal_id"] == str(terminal_id)

    assert capturados[5][1]["usuario_id"] == str(admin_id)
    assert capturados[5][1]["actor_email"] == "admin@github.com"
    assert capturados[5][1]["oauth_provider"] == "github"
    assert capturados[5][1]["role"] == "ADMIN"
    assert capturados[5][1]["terminal_id"] == str(terminal_id)


# ---------------------------------------------------------------------------
# 4. Resiliência (fail-open): coletor de auditoria fora do ar NÃO quebra vendas
# ---------------------------------------------------------------------------


async def test_queda_do_coletor_de_auditoria_nao_bloqueia_post_pedidos(
    client: AsyncClient,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def _timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("servico-autenticacao inacessivel")

    async with httpx.AsyncClient(transport=httpx.MockTransport(_timeout_handler)) as http_mock:
        audit_falho = AuditClient(
            base_url="http://auth-fora:8001",
            internal_token="segredo-nao-pode-vazar-no-log",
            timeout_segundos=0.5,
            http_client=http_mock,
        )
        app.dependency_overrides[get_audit_client] = lambda: audit_falho

        tok = make_test_token(
            role="BARRACA",
            barraca_id=BARRACA_01_ID,
            email="resiliencia@google.com",
            oauth_provider="google",
            auth_method="oauth2",
        )
        with caplog.at_level(logging.WARNING):
            resp = await client.post(
                "/pedidos",
                json={
                    "itens": [
                        {"item_id": str(COXINHA_ID), "quantidade": 1, "preco_unitario": "5.50"}
                    ]
                },
                headers={"Authorization": f"Bearer {tok}"},
            )
            await aguardar_auditorias()

    assert resp.status_code == 201
    assert any("Falha ao enviar evento de auditoria" in r.message for r in caplog.records)
    assert all("segredo-nao-pode-vazar-no-log" not in r.message for r in caplog.records)


async def test_audit_client_ignora_envio_quando_token_vazio() -> None:
    audit = AuditClient(base_url="http://auth:8001", internal_token="")
    actor = TokenPayload(
        sub=str(uuid.uuid4()),
        role="BARRACA",
        barraca_id=str(BARRACA_01_ID),
        email="op@google.com",
        oauth_provider="google",
    )
    assert await audit.registrar_evento(actor=actor, acao="PEDIDO_CRIADO") is False
