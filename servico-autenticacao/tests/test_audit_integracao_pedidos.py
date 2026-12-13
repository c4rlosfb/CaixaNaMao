"""Teste de integração real: `AuditClient` (`servico-pedidos`) -> `POST /audit/events`
e consulta em `GET /audit/acoes` do `servico-autenticacao` (Issue #63 / ADR-011).

Este teste mora na suíte do `servico-autenticacao` porque o coletor exige as
dependências de runtime do auth (`bcrypt`, `sqlalchemy`, `aiosqlite`), enquanto
`AuditClient` + `TokenPayload` do `servico-pedidos` usam apenas pacotes já
declarados em `servico-autenticacao/requirements-dev.txt` (`httpx`, `pyjwt`,
`fastapi`, `pydantic-settings`).
"""

from __future__ import annotations

import contextlib
import importlib
import sys
import uuid
from pathlib import Path

from httpx import AsyncClient

from app.config import settings
from app.models.entities import Barraca, Loja, Usuario
from app.security import criar_access_token, hash_senha
from app.tenancy import LOJA_PADRAO_ID, LOJA_PADRAO_NOME, LOJA_PADRAO_SLUG

RAIZ_REPO = Path(__file__).resolve().parents[2]


@contextlib.contextmanager
def _carregar_audit_client_de_pedidos():
    """Importa `AuditClient` e `TokenPayload` do `servico-pedidos` restaurando `sys.modules['app']`."""
    pedidos_dir = str(RAIZ_REPO / "servico-pedidos")
    salvos = {k: v for k, v in sys.modules.items() if k == "app" or k.startswith("app.")}
    for chave in list(salvos):
        sys.modules.pop(chave, None)

    sys.path.insert(0, pedidos_dir)
    try:
        mod_jwt = importlib.import_module("app.auth.jwt")
        mod_audit = importlib.import_module("app.clients.audit_client")
        yield mod_audit.AuditClient, mod_jwt.TokenPayload
    finally:
        if sys.path and sys.path[0] == pedidos_dir:
            sys.path.pop(0)
        for chave in [k for k in list(sys.modules) if k == "app" or k.startswith("app.")]:
            sys.modules.pop(chave, None)
        sys.modules.update(salvos)


async def test_integracao_real_audit_client_pedidos_para_auth_audit_events(
    client: AsyncClient,
    session_factory,
) -> None:
    """Exercita `AuditClient.registrar_evento()` contra a app FastAPI real do auth."""
    barraca_id = uuid.uuid4()
    usuario_id = uuid.uuid4()
    terminal_id = uuid.uuid4()
    pedido_id = uuid.uuid4()
    corr_id = str(uuid.uuid4())
    req_id = str(uuid.uuid4())

    async with session_factory() as sessao:
        loja = Loja(
            id=LOJA_PADRAO_ID,
            nome=LOJA_PADRAO_NOME,
            slug=LOJA_PADRAO_SLUG,
            ativa=True,
        )
        barraca = Barraca(
            id=barraca_id,
            nome="Barraca Integracao 63",
            ativa=True,
            loja_id=LOJA_PADRAO_ID,
        )
        usuario = Usuario(
            id=usuario_id,
            nome="Operador Integracao",
            login="oauth:google:e2e-63",
            senha_hash=hash_senha("senha-placeholder-oauth"),
            role="BARRACA",
            barraca_id=barraca_id,
            oauth_provider="google",
            oauth_sub="sub-e2e-63",
            email="integracao@google.com",
            ativo=True,
        )
        sessao.add_all([loja, barraca, usuario])
        await sessao.commit()
        jwt_tok, _ = criar_access_token(usuario, auth_method="oauth2")

    with _carregar_audit_client_de_pedidos() as (AuditClient, TokenPayload):
        actor = TokenPayload(
            sub=str(usuario_id),
            role="BARRACA",
            barraca_id=str(barraca_id),
            email="integracao@google.com",
            nome="Operador Integracao",
            oauth_provider="google",
            auth_method="oauth2",
        )

        # 1. Token incorreto -> auth responde 401 e AuditClient retorna False (fail-open)
        audit_errado = AuditClient(
            base_url="http://testserver",
            internal_token="token-incorreto",
            http_client=client,
        )
        ok_errado = await audit_errado.registrar_evento(
            actor=actor,
            acao="PEDIDO_CRIADO",
            recurso_tipo="pedido",
            recurso_id=str(pedido_id),
            barraca_id=barraca_id,
            terminal_id=terminal_id,
            detalhes={"total": "11.00"},
            correlation_id=corr_id,
            request_id=req_id,
            ip_origem="127.0.0.1",
        )
        assert ok_errado is False

        # 2. Token válido -> auth persiste em audit_logs (201) e sanitiza segredos
        audit_ok = AuditClient(
            base_url="http://testserver",
            internal_token=settings.internal_audit_token,
            http_client=client,
        )
        ok_valido = await audit_ok.registrar_evento(
            actor=actor,
            acao="PEDIDO_CRIADO",
            recurso_tipo="pedido",
            recurso_id=str(pedido_id),
            barraca_id=barraca_id,
            terminal_id=terminal_id,
            detalhes={"total": "11.00", "authorization": "Bearer nao-vaza"},
            correlation_id=corr_id,
            request_id=req_id,
            ip_origem="127.0.0.1",
        )
        assert ok_valido is True

    # 3. Consulta via GET /audit/acoes com JWT OAuth real prova persistência e contrato
    resp = await client.get(
        "/audit/acoes",
        params={"correlation_id": corr_id},
        headers={"Authorization": f"Bearer {jwt_tok}"},
    )
    assert resp.status_code == 200, resp.text
    dados = resp.json()
    assert dados["total"] == 1
    item = dados["itens"][0]
    assert item["acao"] == "PEDIDO_CRIADO"
    assert item["actor_email"] == "integracao@google.com"
    assert item["oauth_provider"] == "google"
    assert item["sucesso"] is True
    assert item["servico_origem"] == "servico-pedidos"
    assert item["recurso_tipo"] == "pedido"
    assert item["recurso_id"] == str(pedido_id)
    assert "authorization" not in item["detalhes"]
    assert item["detalhes"]["total"] == "11.00"
