"""Fixtures compartilhadas dos testes do servico-notificacoes."""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timezone
from typing import Any

import pytest

from app.channels import HistoricoNotificacoes, StructuredLogChannel
from app.idempotency import InMemoryIdempotencyStore
from app.processor import EventProcessor


def montar_msg_pedido_criado(
    *,
    event_id: str | None = None,
    correlation_id: str | None = None,
    request_id: str | None = None,
    total: str = "20.10",
    receipt_handle: str = "rh-pedido-1",
) -> dict[str, Any]:
    corr = correlation_id or str(uuid.uuid4())
    req = request_id or str(uuid.uuid4())
    body = {
        "event_id": event_id or str(uuid.uuid4()),
        "event_type": "PedidoCriado",
        "correlation_id": corr,
        "request_id": req,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "payload": {
            "pedido_id": str(uuid.uuid4()),
            "vendedor_id": str(uuid.uuid4()),
            "total": total,
            "itens": [
                {
                    "item_id": "11111111-1111-1111-1111-111111111111",
                    "quantidade": 2,
                    "preco_unitario": "10.05",
                }
            ],
        },
    }
    return {
        "MessageId": f"msg-{uuid.uuid4().hex[:8]}",
        "ReceiptHandle": receipt_handle,
        "Body": json.dumps(body),
        "MessageAttributes": {
            "correlation_id": {"DataType": "String", "StringValue": corr},
            "request_id": {"DataType": "String", "StringValue": req},
        },
    }


def montar_msg_estoque_atualizado(
    *,
    event_id: str | None = None,
    correlation_id: str | None = None,
    request_id: str | None = None,
    tipo_movimentacao: str = "RESERVA",
    quantidade: int = 1,
    quantidade_disponivel: int = 5,
    quantidade_reservada: int = 1,
    receipt_handle: str = "rh-estoque-1",
) -> dict[str, Any]:
    corr = correlation_id or str(uuid.uuid4())
    req = request_id or str(uuid.uuid4())
    body = {
        "event_id": event_id or str(uuid.uuid4()),
        "evento": "EstoqueAtualizado",
        "correlation_id": corr,
        "request_id": req,
        "tipo_movimentacao": tipo_movimentacao,
        "item_id": "44444444-4444-4444-4444-444444444444",
        "pedido_id": str(uuid.uuid4()),
        "quantidade": quantidade,
        "quantidade_disponivel": quantidade_disponivel,
        "quantidade_reservada": quantidade_reservada,
        "ocorrido_em": datetime.now(timezone.utc).isoformat(),
    }
    return {
        "MessageId": f"msg-{uuid.uuid4().hex[:8]}",
        "ReceiptHandle": receipt_handle,
        "Body": json.dumps(body),
        "MessageAttributes": {
            "correlation_id": {"DataType": "String", "StringValue": corr},
            "request_id": {"DataType": "String", "StringValue": req},
        },
    }


@pytest.fixture
def historico() -> HistoricoNotificacoes:
    return HistoricoNotificacoes(max_itens=100)


@pytest.fixture
def idempotency_store() -> InMemoryIdempotencyStore:
    return InMemoryIdempotencyStore(max_items=500)


@pytest.fixture
def processor(
    idempotency_store: InMemoryIdempotencyStore,
    historico: HistoricoNotificacoes,
) -> EventProcessor:
    return EventProcessor(
        idempotency=idempotency_store,
        channels=[StructuredLogChannel(historico)],
        limiar_estoque_baixo=3,
    )
