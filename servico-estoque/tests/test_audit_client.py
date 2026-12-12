"""Testes do `AuditClient` do `servico-estoque` (SQS `caixanamao-auditoria-eventos` + fallback HTTP — Issue #95)."""

from __future__ import annotations

import json
import uuid
from typing import Any
from unittest.mock import MagicMock

import httpx

from app.clients.audit_client import AuditClient, aguardar_auditorias
from app.telemetry import actor_scope, correlation_scope
from app.tenancy import BARRACA_01_ID


async def test_audit_client_estoque_publica_no_sqs_com_contexto_e_sanitiza() -> None:
    sqs_fake = MagicMock()
    sqs_fake.get_queue_url.return_value = {
        "QueueUrl": "https://sqs.us-east-1.amazonaws.com/123456789012/caixanamao-auditoria-eventos"
    }

    audit = AuditClient(
        sqs_queue_name="caixanamao-auditoria-eventos",
        sqs_client=sqs_fake,
        internal_token="",
    )
    assert audit.sqs_configurado is True

    corr_id = str(uuid.uuid4())
    req_id = str(uuid.uuid4())
    actor_id = str(uuid.uuid4())

    with (
        correlation_scope(correlation_id=corr_id, request_id=req_id),
        actor_scope(
            actor_id=actor_id,
            actor_email="operador@github.com",
            oauth_provider="github",
        ),
    ):
        audit.agendar_evento(
            acao="COTA_ALOCADA",
            barraca_id=BARRACA_01_ID,
            recurso_tipo="cota_terminal",
            recurso_id="term-1",
            detalhes={"quantidade": 5, "password": "secret"},
        )
        await aguardar_auditorias()

    sqs_fake.send_message.assert_called_once()
    corpo = json.loads(sqs_fake.send_message.call_args.kwargs["MessageBody"])
    assert corpo["servico_origem"] == "servico-estoque"
    assert corpo["acao"] == "COTA_ALOCADA"
    assert corpo["usuario_id"] == actor_id
    assert corpo["actor_email"] == "operador@github.com"
    assert corpo["oauth_provider"] == "github"
    assert corpo["correlation_id"] == corr_id
    assert corpo["request_id"] == req_id
    assert corpo["detalhes"] == {"quantidade": 5}


async def test_audit_client_estoque_fallback_http_quando_sqs_desabilitado() -> None:
    recebidos: list[dict[str, Any]] = []

    def _handler(req: httpx.Request) -> httpx.Response:
        assert req.headers["x-internal-audit-token"] == "tok-estoque"
        recebidos.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(201, json={"id": str(uuid.uuid4()), "sucesso": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_mock:
        audit = AuditClient(
            base_url="http://auth:8001",
            internal_token="tok-estoque",
            sqs_queue_name="",
            http_client=http_mock,
        )
        assert audit.sqs_configurado is False
        ok = await audit.registrar_evento(
            acao="ESTOQUE_RESERVADO",
            barraca_id=BARRACA_01_ID,
            recurso_tipo="item",
            recurso_id="11111111-1111-1111-1111-111111111111",
        )
        assert ok is True

    assert len(recebidos) == 1
    assert recebidos[0]["servico_origem"] == "servico-estoque"
    assert recebidos[0]["acao"] == "ESTOQUE_RESERVADO"
