"""Testes da Issue #63 — Identidade OAuth no JWT, Propagação gRPC e Auditoria Resiliente."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import uuid
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
import yaml
from httpx import AsyncClient

from app.auth.jwt import TokenPayload, decode_token
from app.clients.audit_client import (
    AuditClient,
    aguardar_auditorias,
    get_audit_client,
    sanitizar_detalhes,
)
from app.clients.estoque_client import (
    AlocarCotaResult,
    DevolverCotaResult,
    StatusCota,
    get_estoque_client,
)
from app.config import Settings, settings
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


# ---------------------------------------------------------------------------
# 5. Endurecimento fail-open (montar_payload + fila limitada) e idempotência
# ---------------------------------------------------------------------------


async def test_audit_client_fail_open_quando_montar_payload_falha(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    audit = AuditClient(base_url="http://auth:8001", internal_token="token-valido")

    def _explodir(**_kwargs):
        raise RuntimeError("falha inesperada ao montar payload")

    monkeypatch.setattr(audit, "montar_payload", _explodir)
    actor = TokenPayload(
        sub=str(uuid.uuid4()),
        role="BARRACA",
        barraca_id=str(BARRACA_01_ID),
        email="op@google.com",
        oauth_provider="google",
    )
    with caplog.at_level(logging.WARNING):
        ok = await audit.registrar_evento(actor=actor, acao="PEDIDO_CRIADO")

    assert ok is False
    assert any("Falha ao enviar evento de auditoria" in r.message for r in caplog.records)


async def test_audit_client_limita_fila_de_tarefas_em_voo(
    caplog: pytest.LogCaptureFixture,
) -> None:
    liberar = asyncio.Event()

    async def _handler_lento(request: httpx.Request) -> httpx.Response:
        await liberar.wait()
        return httpx.Response(201, json={"id": str(uuid.uuid4()), "sucesso": True})

    actor = TokenPayload(
        sub=str(uuid.uuid4()),
        role="BARRACA",
        barraca_id=str(BARRACA_01_ID),
        email="op@google.com",
        oauth_provider="google",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler_lento)) as http_mock:
        audit = AuditClient(
            base_url="http://auth:8001",
            internal_token="token-valido",
            max_inflight=2,
            http_client=http_mock,
        )
        with caplog.at_level(logging.WARNING):
            assert audit.agendar_evento(actor=actor, acao="PEDIDO_CRIADO") is True
            assert audit.agendar_evento(actor=actor, acao="PEDIDO_CRIADO") is True
            assert audit.agendar_evento(actor=actor, acao="PEDIDO_CRIADO") is False
            liberar.set()
            await aguardar_auditorias()

    assert any("Fila de tarefas de auditoria saturada" in r.message for r in caplog.records)


async def test_replays_idempotentes_nao_duplicam_auditoria(
    client: AsyncClient,
    mock_estoque_ok,
) -> None:
    capturados: list[dict] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        capturados.append(json.loads(request.content.decode("utf-8")))
        return httpx.Response(201, json={"id": str(uuid.uuid4()), "sucesso": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_mock:
        audit_real = AuditClient(
            base_url="http://auth-interno:8001",
            internal_token="token-interno-seguro",
            http_client=http_mock,
        )
        app.dependency_overrides[get_audit_client] = lambda: audit_real

        terminal_id = uuid.uuid4()
        tok_op = make_test_token(
            role="BARRACA",
            barraca_id=BARRACA_01_ID,
            email="op@google.com",
            oauth_provider="google",
            auth_method="oauth2",
        )
        tok_admin = make_test_token(
            role="ADMIN",
            barraca_id=None,
            email="admin@github.com",
            oauth_provider="github",
            auth_method="oauth2",
        )

        # 1. POST /pedidos com mesma Idempotency-Key -> apenas 1 evento PEDIDO_CRIADO
        chave_pedido = f"replay-pedido-{uuid.uuid4()}"
        body_pedido = {
            "itens": [{"item_id": str(COXINHA_ID), "quantidade": 1, "preco_unitario": "5.50"}]
        }
        h_pedido = {"Authorization": f"Bearer {tok_op}", "Idempotency-Key": chave_pedido}
        r1 = await client.post("/pedidos", json=body_pedido, headers=h_pedido)
        r2 = await client.post("/pedidos", json=body_pedido, headers=h_pedido)
        assert r1.status_code == 201 and r2.status_code == 201
        assert r1.json()["id"] == r2.json()["id"]

        # 2. Rotas de cota respondendo JA_PROCESSADO -> nenhum evento duplicado
        mock_estoque_ok.alocar_cota_terminal = AsyncMock(
            return_value=AlocarCotaResult(
                sucesso=True,
                status=StatusCota.JA_PROCESSADO,
                mensagem="Replay idempotente",
                cotas=[],
            )
        )
        mock_estoque_ok.devolver_ou_revogar_cota = AsyncMock(
            return_value=DevolverCotaResult(
                sucesso=True,
                status=StatusCota.JA_PROCESSADO,
                mensagem="Replay idempotente",
                cotas=[],
            )
        )
        app.dependency_overrides[get_estoque_client] = lambda: mock_estoque_ok

        r_alocar = await client.post(
            "/estoque/cotas/alocar",
            json={
                "terminal_id": str(terminal_id),
                "itens": [{"item_id": str(COXINHA_ID), "quantidade": 3}],
            },
            headers={"Authorization": f"Bearer {tok_op}", "Idempotency-Key": "k-alocar"},
        )
        r_devolver = await client.post(
            "/estoque/cotas/devolver",
            json={"terminal_id": str(terminal_id), "itens": []},
            headers={"Authorization": f"Bearer {tok_op}", "Idempotency-Key": "k-devolver"},
        )
        r_revogar = await client.post(
            f"/admin/barracas/{BARRACA_01_ID}/cotas/{terminal_id}/revogar",
            headers={"Authorization": f"Bearer {tok_admin}", "Idempotency-Key": "k-revogar"},
        )
        assert r_alocar.status_code == 200
        assert r_devolver.status_code == 200
        assert r_revogar.status_code == 200

        await aguardar_auditorias()

    assert [e["acao"] for e in capturados] == ["PEDIDO_CRIADO"]


# ---------------------------------------------------------------------------
# 6. Consistência de deploy/configuração e integração real Pedidos -> Auth
# ---------------------------------------------------------------------------


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def test_configuracao_deploy_garante_mesmo_internal_audit_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prova que compose, deploy.sh e ambos os serviços compartilham INTERNAL_AUDIT_TOKEN."""
    raiz = _repo_root()
    compose_path = raiz / "docker-compose.yml"
    deploy_path = raiz / "scripts" / "deploy.sh"
    auth_dir = raiz / "servico-autenticacao"
    if not compose_path.is_file() or not deploy_path.is_file():
        pytest.skip("Executando fora do monorepo completo")

    compose = yaml.safe_load(compose_path.read_text(encoding="utf-8"))
    env_pedidos = compose["services"]["servico-pedidos"]["environment"]
    env_auth = compose["services"]["servico-autenticacao"]["environment"]
    assert env_pedidos["INTERNAL_AUDIT_TOKEN"] == env_auth["INTERNAL_AUDIT_TOKEN"]
    assert "AUTH_SERVICE_URL" in env_pedidos

    deploy_txt = deploy_path.read_text(encoding="utf-8")
    assert "INTERNAL_AUDIT_TOKEN=$(gerar_segredo)" in deploy_txt
    assert "! grep -Eq '^INTERNAL_AUDIT_TOKEN=.+' .env" in deploy_txt

    token_compartilhado = "tok-shared-pedidos-auth-63"
    monkeypatch.setenv("INTERNAL_AUDIT_TOKEN", token_compartilhado)
    assert Settings().internal_audit_token == token_compartilhado

    if auth_dir.is_dir():
        env_sub = os.environ.copy()
        env_sub["INTERNAL_AUDIT_TOKEN"] = token_compartilhado
        proc = subprocess.run(
            [sys.executable, "-c", "from app.config import Settings; print(Settings().internal_audit_token)"],
            cwd=str(auth_dir),
            env=env_sub,
            capture_output=True,
            text=True,
            check=True,
        )
        assert proc.stdout.strip() == token_compartilhado


def test_integracao_real_audit_client_para_auth_audit_events(tmp_path: Path) -> None:
    """Integração real sem mock do coletor: payload do AuditClient -> POST /audit/events do auth."""
    raiz = _repo_root()
    auth_dir = raiz / "servico-autenticacao"
    if not auth_dir.is_dir():
        pytest.skip("servico-autenticacao ausente fora do monorepo")

    token_interno = "segredo-integracao-real-63"
    corr_id = str(uuid.uuid4())
    req_id = str(uuid.uuid4())
    terminal_id = uuid.uuid4()
    actor = TokenPayload(
        sub=str(uuid.uuid4()),
        role="BARRACA",
        barraca_id=str(BARRACA_01_ID),
        email="integracao@google.com",
        nome="Operador Integracao",
        oauth_provider="google",
        auth_method="oauth2",
    )
    audit = AuditClient(base_url="http://auth:8001", internal_token=token_interno)
    # usuario_id=None simula evento cujo usuario_id ainda não foi seedado ou sem FK local
    payload = audit.montar_payload(
        actor=actor,
        acao="PEDIDO_CRIADO",
        recurso_tipo="pedido",
        recurso_id=str(uuid.uuid4()),
        barraca_id=BARRACA_01_ID,
        terminal_id=terminal_id,
        detalhes={"total": "11.00", "authorization": "Bearer nao-vaza"},
        correlation_id=corr_id,
        request_id=req_id,
        ip_origem="127.0.0.1",
    )
    assert "authorization" not in payload["detalhes"]

    db_file = (tmp_path / "auth_audit_e2e.db").as_posix()
    script = f"""
import asyncio, json, os, uuid
os.environ["JWT_SECRET"] = "secret-e2e-audit-63"
os.environ["INTERNAL_AUDIT_TOKEN"] = {token_interno!r}
os.environ["DATABASE_URL"] = "sqlite+aiosqlite:///{db_file}"
import httpx
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from app.config import settings
from app.deps import get_sessao
from app.main import app
from app.models.base import Base
from app.models.entities import Barraca, Usuario
from app.security import criar_access_token, hash_senha

payload = json.loads({json.dumps(payload)!r})

async def run():
    settings.internal_audit_token = {token_interno!r}
    settings.jwt_secret = "secret-e2e-audit-63"
    eng = create_async_engine("sqlite+aiosqlite:///{db_file}")
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    sf = async_sessionmaker(eng, expire_on_commit=False)

    async def override_sessao():
        async with sf() as s:
            try:
                yield s
                await s.commit()
            except Exception:
                await s.rollback()
                raise

    app.dependency_overrides[get_sessao] = override_sessao
    async with sf() as s:
        barraca = Barraca(id=uuid.UUID({str(BARRACA_01_ID)!r}), nome="Barraca 01", ativa=True)
        usuario = Usuario(
            id=uuid.UUID(payload["usuario_id"]),
            nome="Operador Integracao",
            login="oauth:google:e2e",
            senha_hash=hash_senha("x" * 16),
            role="BARRACA",
            barraca_id=barraca.id,
            oauth_provider="google",
            oauth_sub="sub-e2e",
            email="integracao@google.com",
            ativo=True,
        )
        s.add_all([barraca, usuario])
        await s.commit()
        jwt_tok, _ = criar_access_token(usuario, auth_method="oauth2")

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://auth") as c:
        r_unauth = await c.post("/audit/events", json=payload, headers={{"X-Internal-Audit-Token": "errado"}})
        assert r_unauth.status_code == 401, r_unauth.text
        r_ok = await c.post(
            "/audit/events",
            json=payload,
            headers={{
                "X-Internal-Audit-Token": {token_interno!r},
                "X-Correlation-ID": payload["correlation_id"],
                "X-Request-ID": payload["request_id"],
            }},
        )
        assert r_ok.status_code == 201, r_ok.text
        r_list = await c.get(
            "/audit/acoes",
            params={{"correlation_id": payload["correlation_id"]}},
            headers={{"Authorization": f"Bearer {{jwt_tok}}"}},
        )
        assert r_list.status_code == 200, r_list.text
        dados = r_list.json()
        assert dados["total"] == 1
        item = dados["itens"][0]
        assert item["acao"] == "PEDIDO_CRIADO"
        assert item["actor_email"] == "integracao@google.com"
        assert item["oauth_provider"] == "google"
        assert item["sucesso"] is True
        assert item["servico_origem"] == "servico-pedidos"
    await eng.dispose()

asyncio.run(run())
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=str(auth_dir),
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
