"""Router administrativo (login mestre — `role == "ADMIN"`).

Permite inspecionar todas as cotas ativas de uma barraca e revogar
forçadamente a cota de um aparelho perdido ou sem bateria (Escrow Recovery,
ADR-008 e ADR-009 — issue #52 e #63), com auditoria explícita do ADMIN.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Body, Depends, Header, Request, status

from app.auth.jwt import TokenPayload
from app.clients.audit_client import AuditClient, get_audit_client
from app.clients.estoque_client import EstoqueClient, StatusCota, get_estoque_client
from app.dependencies import require_admin
from app.schemas.cota import (
    DevolverCotaResponse,
    ListarCotasResponse,
    RevogarCotaAdminRequest,
)
from app.services.cota_helpers import (
    cota_result_para_response,
    raise_for_cota_status,
    request_uuid_de_chave,
)

router = APIRouter(prefix="/admin", tags=["admin"])

AdminDep = Annotated[TokenPayload, Depends(require_admin)]
EstoqueDep = Annotated[EstoqueClient, Depends(get_estoque_client)]
AuditDep = Annotated[AuditClient, Depends(get_audit_client)]


@router.get(
    "/barracas/{barraca_id}/cotas",
    response_model=ListarCotasResponse,
    status_code=status.HTTP_200_OK,
    summary="Lista todas as cotas alocadas em terminais de uma barraca (ADMIN)",
)
async def listar_cotas_barraca_admin(
    barraca_id: uuid.UUID,
    _admin: AdminDep,
    estoque: EstoqueDep,
) -> ListarCotasResponse:
    resultado = await estoque.listar_cotas_barraca(
        barraca_id=barraca_id,
        terminal_id=None,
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
    "/barracas/{barraca_id}/cotas/{terminal_id}/revogar",
    response_model=DevolverCotaResponse,
    status_code=status.HTTP_200_OK,
    summary="Revoga a cota de um terminal perdido e devolve o saldo à barraca (ADMIN)",
)
async def revogar_cota_terminal_admin(
    barraca_id: uuid.UUID,
    terminal_id: uuid.UUID,
    request: Request,
    admin_user: AdminDep,
    estoque: EstoqueDep,
    audit: AuditDep,
    payload: Annotated[RevogarCotaAdminRequest | None, Body()] = None,
    idempotency_key: Annotated[
        str | None,
        Header(
            alias="Idempotency-Key",
            description="Chave idempotente para retry seguro da revogação administrativa",
        ),
    ] = None,
) -> DevolverCotaResponse:
    itens_solicitados = payload.itens if payload is not None else []
    resultado = await estoque.devolver_ou_revogar_cota(
        barraca_id=barraca_id,
        terminal_id=terminal_id,
        itens=[(i.item_id, i.quantidade) for i in itens_solicitados],
        motivo="REVOGACAO_ADMIN",
        request_uuid=request_uuid_de_chave(idempotency_key),
    )
    if not resultado.sucesso:
        raise_for_cota_status(resultado.status, resultado.mensagem)

    if resultado.status is not StatusCota.JA_PROCESSADO:
        audit.agendar_evento(
            actor=admin_user,
            acao="COTA_REVOGADA_ADMIN",
            recurso_tipo="cota",
            recurso_id=str(terminal_id),
            barraca_id=barraca_id,
            terminal_id=terminal_id,
            ip_origem=request.client.host if request.client else None,
            detalhes={
                "motivo": "REVOGACAO_ADMIN",
                "admin_usuario_id": str(admin_user.vendedor_id),
                "admin_email": admin_user.actor_email,
                "terminal_id": str(terminal_id),
                "parcial": bool(itens_solicitados),
                "itens": [
                    {"item_id": str(i.item_id), "quantidade": i.quantidade}
                    for i in itens_solicitados
                ],
            },
        )

    return DevolverCotaResponse(
        sucesso=True,
        status=resultado.status.value,
        mensagem=resultado.mensagem,
        cotas=[cota_result_para_response(c) for c in resultado.cotas],
    )
