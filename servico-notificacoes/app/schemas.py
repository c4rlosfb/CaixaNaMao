"""Schemas Pydantic para contratos de eventos SQS e notificações geradas.

Alinhados exatamente aos envelopes publicados por:
- `servico-pedidos/app/clients/sqs_client.py` (`PedidoCriado`)
- `servico-estoque/app/clients/event_publisher.py` (`EstoqueAtualizado`)
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field


class TipoNotificacao(str, Enum):
    CONFIRMACAO_PEDIDO = "CONFIRMACAO_PEDIDO"
    ATUALIZACAO_ESTOQUE = "ATUALIZACAO_ESTOQUE"
    ALERTA_ESTOQUE_BAIXO = "ALERTA_ESTOQUE_BAIXO"
    ALERTA_ESTOQUE_ESGOTADO = "ALERTA_ESTOQUE_ESGOTADO"


class SeveridadeNotificacao(str, Enum):
    INFO = "INFO"
    WARNING = "WARNING"
    CRITICAL = "CRITICAL"


# ---------------------------------------------------------------------------
# Contratos de entrada (eventos consumidos das filas SQS)
# ---------------------------------------------------------------------------


class ItemPedidoEvento(BaseModel):
    item_id: uuid.UUID
    quantidade: int = Field(gt=0)
    preco_unitario: Decimal = Field(gt=0)


class PedidoCriadoPayload(BaseModel):
    pedido_id: uuid.UUID
    vendedor_id: uuid.UUID
    total: Decimal = Field(ge=0)
    itens: list[ItemPedidoEvento] = Field(min_length=1)


class PedidoCriadoEvent(BaseModel):
    event_id: str = Field(min_length=1)
    event_type: Literal["PedidoCriado"]
    correlation_id: str | None = None
    request_id: str | None = None
    timestamp: str | None = None
    payload: PedidoCriadoPayload


class EstoqueAtualizadoEvent(BaseModel):
    event_id: str = Field(min_length=1)
    evento: Literal["EstoqueAtualizado"]
    correlation_id: str | None = None
    request_id: str | None = None
    tipo_movimentacao: str = Field(min_length=1)
    item_id: uuid.UUID
    pedido_id: uuid.UUID
    quantidade: int = Field(gt=0)
    quantidade_disponivel: int = Field(ge=0)
    quantidade_reservada: int = Field(ge=0)
    ocorrido_em: str | None = None


# ---------------------------------------------------------------------------
# Notificação gerada e respostas da API de observabilidade
# ---------------------------------------------------------------------------


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Notificacao(BaseModel):
    id: uuid.UUID = Field(default_factory=uuid.uuid4)
    event_id: str
    fila_origem: str
    tipo: TipoNotificacao
    severidade: SeveridadeNotificacao
    titulo: str
    mensagem: str
    correlation_id: str
    request_id: str
    detalhes: dict[str, Any] = Field(default_factory=dict)
    processado_em: datetime = Field(default_factory=_utcnow)


class NotificacoesListResponse(BaseModel):
    total: int
    itens: list[Notificacao]
