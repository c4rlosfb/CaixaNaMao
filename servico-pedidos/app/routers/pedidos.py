"""Router de pedidos — endpoints online (§3.2), sincronização offline (ADR-009) e auditoria (#63)."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Request, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.jwt import TokenPayload
from app.clients.audit_client import AuditClient, get_audit_client
from app.clients.estoque_client import EstoqueClient, get_estoque_client
from app.clients.sqs_client import SQSClient, get_sqs_client
from app.dependencies import get_current_user, get_db, require_barraca
from app.schemas.cota import SincronizarOfflineRequest, SincronizarOfflineResponse
from app.schemas.pedido import PedidoCreate, PedidoListResponse, PedidoResponse
from app.services.pedido_service import PedidoService
from app.telemetry import validar_uuid

router = APIRouter(prefix="/pedidos", tags=["pedidos"])

# Dependências declaradas com `Annotated` (idioma atual do FastAPI): sem chamada de
# função em default de parâmetro e com a assinatura mais legível.
SessaoDep = Annotated[AsyncSession, Depends(get_db)]
UsuarioDep = Annotated[TokenPayload, Depends(get_current_user)]
BarracaDep = Annotated[TokenPayload, Depends(require_barraca)]
EstoqueDep = Annotated[EstoqueClient, Depends(get_estoque_client)]
SqsDep = Annotated[SQSClient, Depends(get_sqs_client)]
AuditDep = Annotated[AuditClient, Depends(get_audit_client)]


def _make_service(db: SessaoDep, estoque: EstoqueDep, sqs: SqsDep) -> PedidoService:
    return PedidoService(db=db, estoque=estoque, sqs=sqs)


ServicoDep = Annotated[PedidoService, Depends(_make_service)]


def _ip_cliente(request: Request) -> str | None:
    return request.client.host if request.client else None


def _terminal_uuid(valor: str | None) -> uuid.UUID | None:
    valido = validar_uuid(valor)
    return uuid.UUID(valido) if valido is not None else None


@router.post(
    "/sincronizar-offline",
    response_model=SincronizarOfflineResponse,
    status_code=status.HTTP_200_OK,
    summary="Sincroniza em lote vendas registradas offline contra a cota do terminal",
    description=(
        "Processa de forma idempotente as vendas realizadas offline no PWA, abatendo cada "
        "venda da cota Escrow do terminal via gRPC (`ConfirmarConsumoCota`) e persistindo "
        "os pedidos com o `pedido_id` UUIDv4 original. Reenvios do mesmo lote retornam "
        "`SINCRONIZADO_ANTERIORMENTE` sem duplicar pedidos ou debitar estoque duas vezes."
    ),
)
async def sincronizar_offline(
    payload: SincronizarOfflineRequest,
    request: Request,
    current_user: BarracaDep,
    service: ServicoDep,
    audit: AuditDep,
) -> SincronizarOfflineResponse:
    assert current_user.barraca_id is not None
    resposta = await service.sincronizar_offline(
        vendedor_id=current_user.vendedor_id,
        barraca_id=current_user.barraca_id,
        payload=payload,
    )
    audit.agendar_evento(
        actor=current_user,
        acao="SYNC_OFFLINE",
        recurso_tipo="pedido",
        recurso_id=str(payload.terminal_id),
        barraca_id=current_user.barraca_id,
        terminal_id=payload.terminal_id,
        ip_origem=_ip_cliente(request),
        detalhes={
            "quantidade_vendas": len(payload.vendas),
            "devolver_cota_restante": payload.devolver_cota_restante,
            "sincronizados": [
                str(r.pedido_id) for r in resposta.resultados if r.status == "SINCRONIZADO"
            ],
            "duplicados": [
                str(r.pedido_id)
                for r in resposta.resultados
                if r.status == "SINCRONIZADO_ANTERIORMENTE"
            ],
            "erros": [
                {"pedido_id": str(r.pedido_id), "status": r.status}
                for r in resposta.resultados
                if r.status not in ("SINCRONIZADO", "SINCRONIZADO_ANTERIORMENTE")
            ],
        },
    )
    return resposta


@router.post(
    "",
    response_model=PedidoResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Cria um novo pedido",
    description=(
        "Recebe os itens do pedido, reserva o estoque via gRPC no servico-estoque, "
        "persiste o pedido e publica o evento PedidoCriado no SQS.\n\n"
        "Envie o header `Idempotency-Key` para tornar o POST seguro a retry: a "
        "mesma chave devolve o mesmo pedido e não reserva estoque de novo."
    ),
)
async def criar_pedido(
    payload: PedidoCreate,
    request: Request,
    current_user: BarracaDep,
    service: ServicoDep,
    audit: AuditDep,
    idempotency_key: Annotated[
        str | None,
        Header(
            alias="Idempotency-Key",
            description="Chave do cliente para tornar a criação idempotente (retry seguro)",
        ),
    ] = None,
    x_terminal_id: Annotated[
        str | None,
        Header(
            alias="X-Terminal-ID",
            description="UUID opcional do terminal que originou o pedido",
        ),
    ] = None,
) -> PedidoResponse:
    assert current_user.barraca_id is not None
    pedido, criado_novo = await service.criar_pedido_com_status(
        vendedor_id=current_user.vendedor_id,
        payload=payload,
        idempotency_key=idempotency_key,
        barraca_id=current_user.barraca_id,
    )
    if criado_novo:
        audit.agendar_evento(
            actor=current_user,
            acao="PEDIDO_CRIADO",
            recurso_tipo="pedido",
            recurso_id=str(pedido.id),
            barraca_id=pedido.barraca_id,
            terminal_id=_terminal_uuid(x_terminal_id),
            ip_origem=_ip_cliente(request),
            detalhes={
                "total": str(pedido.total),
                "quantidade_itens": len(pedido.itens),
                "itens": [
                    {"item_id": str(i.item_id), "quantidade": i.quantidade} for i in pedido.itens
                ],
            },
        )
    return PedidoResponse.model_validate(pedido)


@router.get(
    "/{pedido_id}",
    response_model=PedidoResponse,
    summary="Consulta um pedido por ID",
)
async def get_pedido(
    pedido_id: uuid.UUID,
    current_user: UsuarioDep,
    service: ServicoDep,
) -> PedidoResponse:
    pedido = await service.buscar_pedido(
        pedido_id=pedido_id,
        vendedor_id=current_user.vendedor_id,
        barraca_id=current_user.barraca_id,
        is_admin=current_user.is_admin,
    )
    return PedidoResponse.model_validate(pedido)


@router.get(
    "",
    response_model=PedidoListResponse,
    summary="Lista pedidos do vendedor autenticado",
)
async def listar_pedidos(
    current_user: UsuarioDep,
    service: ServicoDep,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PedidoListResponse:
    total, pedidos = await service.listar_pedidos(
        vendedor_id=current_user.vendedor_id,
        limit=limit,
        offset=offset,
        barraca_id=current_user.barraca_id,
    )
    return PedidoListResponse(
        total=total,
        items=[PedidoResponse.model_validate(p) for p in pedidos],
    )


@router.patch(
    "/{pedido_id}/cancelar",
    response_model=PedidoResponse,
    summary="Cancela um pedido e libera o estoque reservado",
)
async def cancelar_pedido(
    pedido_id: uuid.UUID,
    request: Request,
    current_user: UsuarioDep,
    service: ServicoDep,
    audit: AuditDep,
) -> PedidoResponse:
    pedido = await service.cancelar_pedido(
        pedido_id=pedido_id,
        vendedor_id=current_user.vendedor_id,
        barraca_id=current_user.barraca_id,
        is_admin=current_user.is_admin,
    )
    audit.agendar_evento(
        actor=current_user,
        acao="PEDIDO_CANCELADO",
        recurso_tipo="pedido",
        recurso_id=str(pedido.id),
        barraca_id=pedido.barraca_id,
        terminal_id=pedido.terminal_id,
        ip_origem=_ip_cliente(request),
        detalhes={
            "total": str(pedido.total),
            "quantidade_itens": len(pedido.itens),
        },
    )
    return PedidoResponse.model_validate(pedido)
