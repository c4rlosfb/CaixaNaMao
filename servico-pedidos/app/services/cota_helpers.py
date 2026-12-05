"""Helpers compartilhados para endpoints Escrow (cotas de terminais e recuperação ADMIN)."""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

from fastapi import HTTPException, status

from app.clients.estoque_client import CotaTerminalResult, StatusCota
from app.config import settings
from app.schemas.cota import CotaTerminalResponse
from app.schemas.produto import CATALOGO_PRODUTOS_MAP

_NAMESPACE_COTA_REQUEST = "caixanamao/cotas/request"


def request_uuid_de_chave(idempotency_key: str | None) -> uuid.UUID:
    """Deriva um `request_uuid` determinístico a partir da `Idempotency-Key` (ou gera UUIDv4)."""
    if not idempotency_key:
        return uuid.uuid4()
    return uuid.uuid5(uuid.NAMESPACE_URL, f"{_NAMESPACE_COTA_REQUEST}/{idempotency_key}")


def _esta_expirada(expira_em: str) -> bool:
    if not expira_em:
        return False
    try:
        dt = datetime.fromisoformat(expira_em.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt <= datetime.now(timezone.utc)
    except ValueError:
        return False


def cota_result_para_response(cota: CotaTerminalResult) -> CotaTerminalResponse:
    """Converte o DTO gRPC em schema REST enriquecido com nome do produto e flag `expirada`."""
    produto = CATALOGO_PRODUTOS_MAP.get(cota.item_id)
    return CotaTerminalResponse(
        item_id=cota.item_id,
        item_nome=produto["nome"] if produto is not None else None,
        terminal_id=cota.terminal_id,
        quantidade_alocada=cota.quantidade_alocada,
        expira_em=cota.expira_em,
        expirada=_esta_expirada(cota.expira_em),
    )


def raise_for_cota_status(status_cota: StatusCota, mensagem: str) -> None:
    """Traduz status de erro gRPC das RPCs de cota em HTTPException adequada."""
    if status_cota == StatusCota.INDISPONIVEL:
        retry_after = str(max(1, int(round(settings.circuit_breaker_reset_segundos))))
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=mensagem or "Serviço de estoque indisponível, tente novamente em instantes",
            headers={"Retry-After": retry_after},
        )
    if status_cota == StatusCota.ESTOQUE_BLOQUEADO:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=mensagem or "Item momentaneamente bloqueado, tente novamente",
            headers={"Retry-After": "1"},
        )
    if status_cota in (
        StatusCota.ESTOQUE_INSUFICIENTE,
        StatusCota.COTA_INSUFICIENTE,
        StatusCota.INVALID_ARGUMENT,
    ):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=mensagem or "Operação de cota recusada por saldo insuficiente ou dados inválidos",
        )
    if status_cota in (StatusCota.ITEM_NAO_ENCONTRADO, StatusCota.COTA_NAO_ENCONTRADA):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=mensagem or "Item ou cota não encontrada para esta barraca",
        )
    raise HTTPException(
        status_code=status.HTTP_502_BAD_GATEWAY,
        detail=mensagem or "Erro ao comunicar com o serviço de estoque",
    )
