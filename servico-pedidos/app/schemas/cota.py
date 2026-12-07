"""Schemas Pydantic para cotas Escrow por terminal e sincronização offline em lote.

Contrato REST alinhado com ADR-008, ADR-009, issue #52 e `frontend-pwa/js/api.js`.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, Field, field_validator, model_validator

from app.schemas.pedido import ItemPedidoCreate


class CotaItemRequest(BaseModel):
    item_id: uuid.UUID
    quantidade: int = Field(gt=0, description="Quantidade a movimentar (deve ser maior que zero)")


class CotaTerminalResponse(BaseModel):
    item_id: uuid.UUID
    item_nome: str | None = None
    terminal_id: uuid.UUID
    quantidade_alocada: int = Field(ge=0)
    expira_em: str
    expirada: bool = False


class AlocarCotaRequest(BaseModel):
    terminal_id: uuid.UUID
    itens: list[CotaItemRequest] = Field(
        min_length=1,
        max_length=100,
        description="Itens e quantidades a alocar no terminal",
    )
    ttl_segundos: int = Field(
        default=0,
        ge=0,
        le=86400,
        description="TTL do lease em segundos (0 = padrão do servico-estoque)",
    )

    @field_validator("itens")
    @classmethod
    def itens_sem_duplicatas(cls, v: list[CotaItemRequest]) -> list[CotaItemRequest]:
        ids = [str(i.item_id) for i in v]
        if len(ids) != len(set(ids)):
            raise ValueError("Itens duplicados na alocação de cota não são permitidos")
        return v


class AlocarCotaResponse(BaseModel):
    sucesso: bool
    status: str
    mensagem: str
    cotas: list[CotaTerminalResponse]


class DevolverCotaRequest(BaseModel):
    terminal_id: uuid.UUID
    itens: list[CotaItemRequest] = Field(
        default_factory=list,
        max_length=100,
        description="Lista de itens a devolver; vazia devolve toda a cota do terminal",
    )

    @field_validator("itens")
    @classmethod
    def itens_sem_duplicatas(cls, v: list[CotaItemRequest]) -> list[CotaItemRequest]:
        ids = [str(i.item_id) for i in v]
        if len(ids) != len(set(ids)):
            raise ValueError("Itens duplicados na devolução de cota não são permitidos")
        return v


class RevogarCotaAdminRequest(BaseModel):
    itens: list[CotaItemRequest] = Field(
        default_factory=list,
        max_length=100,
        description="Itens a revogar; vazia ou omitida revoga todas as cotas do terminal",
    )

    @field_validator("itens")
    @classmethod
    def itens_sem_duplicatas(cls, v: list[CotaItemRequest]) -> list[CotaItemRequest]:
        ids = [str(i.item_id) for i in v]
        if len(ids) != len(set(ids)):
            raise ValueError("Itens duplicados na revogação de cota não são permitidos")
        return v


class DevolverCotaResponse(BaseModel):
    sucesso: bool
    status: str
    mensagem: str
    cotas: list[CotaTerminalResponse]


class ListarCotasResponse(BaseModel):
    cotas: list[CotaTerminalResponse]


# ---------------------------------------------------------------------------
# Sincronização offline em lote (POST /pedidos/sincronizar-offline)
# ---------------------------------------------------------------------------


class VendaOfflineCreate(BaseModel):
    pedido_id: uuid.UUID = Field(
        description="UUIDv4 gerado offline no PWA — chave de idempotência da venda"
    )
    criado_em_offline: datetime = Field(
        description="Timestamp RFC 3339 (UTC) em que a venda foi registrada offline"
    )
    itens: list[ItemPedidoCreate] = Field(
        min_length=1,
        max_length=100,
        description="Itens vendidos offline (pelo menos 1, sem duplicatas)",
    )

    @field_validator("criado_em_offline")
    @classmethod
    def garantir_timezone_utc(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            return v.replace(tzinfo=timezone.utc)
        return v.astimezone(timezone.utc)

    @field_validator("itens")
    @classmethod
    def itens_sem_duplicatas(cls, v: list[ItemPedidoCreate]) -> list[ItemPedidoCreate]:
        ids = [str(i.item_id) for i in v]
        if len(ids) != len(set(ids)):
            raise ValueError("Itens duplicados na mesma venda offline não são permitidos")
        return v


class SincronizarOfflineRequest(BaseModel):
    terminal_id: uuid.UUID
    vendas: list[VendaOfflineCreate] = Field(
        default_factory=list,
        max_length=200,
        description="Lote de vendas pendentes registradas offline pelo terminal",
    )
    devolver_cota_restante: bool = Field(
        default=False,
        description="Se true, devolve automaticamente o saldo remanescente da cota após o lote",
    )

    @model_validator(mode="after")
    def validar_lote_nao_vazio(self) -> SincronizarOfflineRequest:
        if not self.vendas and not self.devolver_cota_restante:
            raise ValueError(
                "Informe ao menos uma venda para sincronizar ou marque devolver_cota_restante=true"
            )
        return self


StatusSyncVenda = Literal[
    "SINCRONIZADO",
    "SINCRONIZADO_ANTERIORMENTE",
    "ERRO_COTA_INSUFICIENTE",
    "ERRO",
]


class ResultadoVendaSync(BaseModel):
    pedido_id: uuid.UUID
    status: StatusSyncVenda
    mensagem: str


class SincronizarOfflineResponse(BaseModel):
    resultados: list[ResultadoVendaSync]
    cotas: list[CotaTerminalResponse]
