"""Router de cotas Escrow por terminal (ADR-008, ADR-009 — issue #52 e #63).

Expõe alocação, consulta e devolução voluntária de cotas para operadores de
barraca autenticados (`role == "BARRACA"`), sempre isolando pelo `barraca_id`
do JWT e registrando auditoria assíncrona das operações mutáveis.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Request, status

from app.auth.jwt import TokenPayload
from app.clients.audit_client import AuditClient, get_audit_client
from app.clients.estoque_client import EstoqueClient, StatusCota, get_estoque_client
from app.dependencies import require_barraca
from app.schemas.cota import (
    AlocarCotaRequest,
    AlocarCotaResponse,
    DevolverCotaRequest,
    DevolverCotaResponse,
    ListarCotasResponse,
)
from app.services.cota_helpers import (
    cota_result_para_response,
    raise_for_cota_status,
    request_uuid_de_chave,
)

router = APIRouter(prefix="/estoque/cotas", tags=["cotas"])

BarracaDep = Annotated[TokenPayload, Depends(require_barraca)]
EstoqueDep = Annotated[EstoqueClient, Depends(get_estoque_client)]
AuditDep = Annotated[AuditClient, Depends(get_audit_client)]


@router.post(
    "/alocar",
    response_model=AlocarCotaResponse,
    status_code=status.HTTP_200_OK,
    summary="Aloca cota Escrow do estoque da barraca para um terminal",
)
async def alocar_cota(
    payload: AlocarCotaRequest,
    request: Request,
    current_user: BarracaDep,
    estoque: EstoqueDep,
    audit: AuditDep,
    idempotency_key: Annotated[
        str | None,
        Header(
            alias="Idempotency-Key",
            description="Chave idempotente para retry seguro de alocação de cota",
        ),
    ] = None,
) -> AlocarCotaResponse:
    assert current_user.barraca_id is not None
    resultado = await estoque.alocar_cota_terminal(
        barraca_id=current_user.barraca_id,
        terminal_id=payload.terminal_id,
        itens=[(i.item_id, i.quantidade) for i in payload.itens],
        request_uuid=request_uuid_de_chave(idempotency_key),
        ttl_segundos=payload.ttl_segundos,
    )
    if not resultado.sucesso:
        raise_for_cota_status(resultado.status, resultado.mensagem)

    if resultado.status is not StatusCota.JA_PROCESSADO:
        audit.agendar_evento(
            actor=current_user,
            acao="COTA_ALOCADA",
            recurso_tipo="cota",
            recurso_id=str(payload.terminal_id),
            barraca_id=current_user.barraca_id,
            terminal_id=payload.terminal_id,
            ip_origem=request.client.host if request.client else None,
            detalhes={
                "ttl_segundos": payload.ttl_segundos,
                "itens": [
                    {"item_id": str(i.item_id), "quantidade": i.quantidade} for i in payload.itens
                ],
            },
        )

    return AlocarCotaResponse(
        sucesso=True,
        status=resultado.status.value,
        mensagem=resultado.mensagem,
        cotas=[cota_result_para_response(c) for c in resultado.cotas],
    )


@router.get(
    "/{terminal_id}",
    response_model=ListarCotasResponse,
    status_code=status.HTTP_200_OK,
    summary="Lista as cotas ativas de um terminal da barraca autenticada",
)
async def listar_cotas_terminal(
    terminal_id: uuid.UUID,
    current_user: BarracaDep,
    estoque: EstoqueDep,
) -> ListarCotasResponse:
    assert current_user.barraca_id is not None
    resultado = await estoque.listar_cotas_barraca(
        barraca_id=current_user.barraca_id,
        terminal_id=terminal_id,
    )
    if not resultado.sucesso:
        raise_for_cota_status(
            StatusCota.INDISPONIVEL if resultado.indisponivel else StatusCota.ERRO,
            resultado.mensagem,
        )
    return ListarCotasResponse(
        cotas=[cota_result_para_response(c) for c in resultado.cotas],
    )


@router.post(
    "/devolver",
    response_model=DevolverCotaResponse,
    status_code=status.HTTP_200_OK,
    summary="Devolve voluntariamente a cota não utilizada do terminal ao saldo da barraca",
)
async def devolver_cota(
    payload: DevolverCotaRequest,
    request: Request,
    current_user: BarracaDep,
    estoque: EstoqueDep,
    audit: AuditDep,
    idempotency_key: Annotated[
        str | None,
        Header(
            alias="Idempotency-Key",
            description="Chave idempotente para retry seguro de devolução de cota",
        ),
    ] = None,
) -> DevolverCotaResponse:
    assert current_user.barraca_id is not None
    resultado = await estoque.devolver_ou_revogar_cota(
        barraca_id=current_user.barraca_id,
        terminal_id=payload.terminal_id,
        itens=[(i.item_id, i.quantidade) for i in payload.itens],
        motivo="DEVOLUCAO_VOLUNTARIA",
        request_uuid=request_uuid_de_chave(idempotency_key),
    )
    if not resultado.sucesso:
        raise_for_cota_status(resultado.status, resultado.mensagem)

    if resultado.status is not StatusCota.JA_PROCESSADO:
        audit.agendar_evento(
            actor=current_user,
            acao="COTA_DEVOLVIDA",
            recurso_tipo="cota",
            recurso_id=str(payload.terminal_id),
            barraca_id=current_user.barraca_id,
            terminal_id=payload.terminal_id,
            ip_origem=request.client.host if request.client else None,
            detalhes={
                "devolucao_total": len(payload.itens) == 0,
                "itens": [
                    {"item_id": str(i.item_id), "quantidade": i.quantidade} for i in payload.itens
                ],
            },
        )

    return DevolverCotaResponse(
        sucesso=True,
        status=resultado.status.value,
        mensagem=resultado.mensagem,
        cotas=[cota_result_para_response(c) for c in resultado.cotas],
    )
