"""Router de pedidos — endpoints online (§3.2), sincronização offline (ADR-009) e auditoria (#63)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.jwt import TokenPayload, decode_token
from app.clients.audit_client import AuditClient, get_audit_client
from app.clients.estoque_client import EstoqueClient, get_estoque_client
from app.clients.loja_client import LojaClient, get_loja_client
from app.clients.sqs_client import SQSClient, get_sqs_client
from app.config import settings
from app.db import AsyncSessionFactory, get_read_db
from app.dependencies import get_current_user, get_db, get_optional_user, require_barraca
from app.schemas.cota import SincronizarOfflineRequest, SincronizarOfflineResponse
from app.schemas.pedido import (
    PedidoAsyncAcceptedResponse,
    PedidoCreate,
    PedidoListResponse,
    PedidoResponse,
)
from app.services.pedido_eventos import PedidoEventBus, get_pedido_event_bus
from app.services.pedido_service import PedidoService, preparar_pedido_async
from app.telemetry import get_correlation_id, get_request_id, set_actor_context, validar_uuid

router = APIRouter(prefix="/pedidos", tags=["pedidos"])

# Dependências declaradas com `Annotated` (idioma atual do FastAPI): sem chamada de
# função em default de parâmetro e com a assinatura mais legível.
SessaoDep = Annotated[AsyncSession, Depends(get_db)]
SessaoLeituraDep = Annotated[AsyncSession, Depends(get_read_db)]
UsuarioDep = Annotated[TokenPayload, Depends(get_current_user)]
BarracaDep = Annotated[TokenPayload, Depends(require_barraca)]
EstoqueDep = Annotated[EstoqueClient, Depends(get_estoque_client)]
LojaClientDep = Annotated[LojaClient, Depends(get_loja_client)]
SqsDep = Annotated[SQSClient, Depends(get_sqs_client)]
AuditDep = Annotated[AuditClient, Depends(get_audit_client)]
EventBusDep = Annotated[PedidoEventBus, Depends(get_pedido_event_bus)]
UsuarioOpcionalDep = Annotated[TokenPayload | None, Depends(get_optional_user)]


def _make_service(db: SessaoDep, estoque: EstoqueDep, sqs: SqsDep) -> PedidoService:
    return PedidoService(db=db, estoque=estoque, sqs=sqs)


def _make_read_service(
    db: SessaoLeituraDep, estoque: EstoqueDep, sqs: SqsDep
) -> PedidoService:
    """Serviço de leitura: listagens tolerantes a atraso vão para a réplica."""
    return PedidoService(db=db, estoque=estoque, sqs=sqs)


ServicoDep = Annotated[PedidoService, Depends(_make_service)]
ServicoLeituraDep = Annotated[PedidoService, Depends(_make_read_service)]


def _ip_cliente(request: Request) -> str | None:
    return request.client.host if request.client else None


def _terminal_uuid(valor: str | None) -> uuid.UUID | None:
    valido = validar_uuid(valor)
    return uuid.UUID(valido) if valido is not None else None


def _autenticar_sse(
    current_user: TokenPayload | None,
    access_token: str | None,
    token: str | None,
) -> TokenPayload:
    """Autentica via header Authorization Bearer ou query param (compatível com EventSource)."""
    if current_user is not None:
        return current_user
    bruto = (access_token or token or "").strip()
    if not bruto:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token de autenticação ausente",
            headers={"WWW-Authenticate": "Bearer"},
        )
    usuario = decode_token(bruto)
    set_actor_context(
        actor_id=str(usuario.vendedor_id),
        actor_email=usuario.actor_email,
        oauth_provider=usuario.oauth_provider,
    )
    return usuario


def _fabrica_sessao_sse(request: Request):
    """Resolve sessões de leitura respeitando `dependency_overrides[get_db]` em testes."""
    override = request.app.dependency_overrides.get(get_db)
    if override is None:
        return AsyncSessionFactory

    @asynccontextmanager
    async def _sessao_override() -> AsyncGenerator[AsyncSession, None]:
        gerador = override()
        sessao = await anext(gerador)
        try:
            yield sessao
        finally:
            await gerador.aclose()

    return _sessao_override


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
    "/async",
    response_model=PedidoAsyncAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
    summary="Enfileira a criação assíncrona de um pedido via AWS SQS (202 Accepted)",
    description=(
        "Valida JWT e catálogo localmente, deriva `pedido_id` determinístico "
        "(`Idempotency-Key` ou UUIDv4) e publica o comando na fila `caixanamao-comandos-pedidos` "
        "**antes** de tocar no `servico-estoque` ou no `pedidos_db` "
        "(padrão *Queue-Based Load Leveling* + *Competing Consumers*)."
    ),
)
async def criar_pedido_async(
    payload: PedidoCreate,
    request: Request,
    current_user: BarracaDep,
    sqs: SqsDep,
    event_bus: EventBusDep,
    idempotency_key: Annotated[
        str | None,
        Header(
            alias="Idempotency-Key",
            description="Chave opcional do cliente para derivar `pedido_id` determinístico",
        ),
    ] = None,
    x_terminal_id: Annotated[
        str | None,
        Header(
            alias="X-Terminal-ID",
            description="UUID opcional do terminal que originou o pedido",
        ),
    ] = None,
) -> PedidoAsyncAcceptedResponse:
    assert current_user.barraca_id is not None
    pedido_id, _ = preparar_pedido_async(
        barraca_id=current_user.barraca_id,
        payload=payload,
        idempotency_key=idempotency_key,
    )
    corr_id = get_correlation_id() or str(uuid.uuid4())
    req_id = get_request_id() or str(uuid.uuid4())
    terminal_uuid = _terminal_uuid(x_terminal_id)

    comando = {
        "command_id": str(uuid.uuid4()),
        "command_type": "CriarPedido",
        "pedido_id": str(pedido_id),
        "vendedor_id": str(current_user.vendedor_id),
        "barraca_id": str(current_user.barraca_id),
        "idempotency_key": idempotency_key,
        "terminal_id": str(terminal_uuid) if terminal_uuid is not None else None,
        "ip_origem": _ip_cliente(request),
        "correlation_id": corr_id,
        "request_id": req_id,
        "actor": {
            "sub": str(current_user.vendedor_id),
            "role": current_user.role,
            "barraca_id": str(current_user.barraca_id),
            "email": current_user.actor_email,
            "nome": current_user.actor_nome,
            "oauth_provider": current_user.oauth_provider,
            "auth_method": current_user.auth_method,
        },
        "itens": [
            {
                "item_id": str(item.item_id),
                "quantidade": item.quantidade,
                "preco_unitario": str(item.preco_unitario),
            }
            for item in payload.itens
        ],
        "enfileirado_em": datetime.now(timezone.utc).isoformat(),
    }

    publicado = await asyncio.to_thread(sqs.publish_comando_pedido, comando)
    if not publicado:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Fila de comandos de pedidos temporariamente indisponível",
            headers={"Retry-After": "5"},
        )

    event_bus.registrar_enfileirado(
        pedido_id,
        barraca_id=current_user.barraca_id,
        vendedor_id=current_user.vendedor_id,
        correlation_id=corr_id,
    )
    return PedidoAsyncAcceptedResponse(
        pedido_id=pedido_id,
        status="ENFILEIRADO",
        status_url=f"/pedidos/{pedido_id}",
        eventos_url=f"/pedidos/{pedido_id}/eventos",
        correlation_id=corr_id,
    )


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
    "/{pedido_id}/eventos",
    summary="Stream Server-Sent Events (SSE) de confirmação/falha do pedido assíncrono",
    description=(
        "Notifica o cliente em tempo real (`text/event-stream`) assim que o pedido enfileirado "
        "em `POST /pedidos/async` é confirmado por uma réplica consumidora ou falha."
    ),
)
async def eventos_pedido_sse(
    pedido_id: uuid.UUID,
    request: Request,
    event_bus: EventBusDep,
    current_user: UsuarioOpcionalDep = None,
    access_token: Annotated[
        str | None,
        Query(description="JWT opcional via query para compatibilidade com EventSource do navegador"),
    ] = None,
    token: Annotated[
        str | None,
        Query(description="Alias opcional de access_token para EventSource"),
    ] = None,
) -> StreamingResponse:
    usuario = _autenticar_sse(current_user, access_token, token)
    session_factory = _fabrica_sessao_sse(request)

    # Isolamento multi-tenant pré-stream caso o pedido já exista localmente ou no banco
    estado_local = event_bus.obter_estado_local(pedido_id)
    if (
        estado_local is not None
        and not usuario.is_admin
        and str(estado_local.get("barraca_id")) != str(usuario.barraca_id)
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Pedido {pedido_id} não encontrado",
        )

    persistido = await event_bus.consultar_pedido_persistido(pedido_id, session_factory)
    if (
        persistido is not None
        and not usuario.is_admin
        and str(persistido.get("barraca_id")) != str(usuario.barraca_id)
    ):
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Pedido {pedido_id} não encontrado",
        )

    gerador = event_bus.stream_eventos(
        pedido_id,
        current_user=usuario,
        session_factory=session_factory,
        timeout_segundos=settings.sse_timeout_segundos,
        poll_interval_segundos=settings.sse_poll_interval_segundos,
    )
    return StreamingResponse(
        gerador,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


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
    summary="Lista pedidos do vendedor autenticado ou da barraca (LOJA/ADMIN)",
)
async def listar_pedidos(
    request: Request,
    current_user: UsuarioDep,
    service: ServicoLeituraDep,
    loja_client: LojaClientDep,
    barraca_id: Annotated[
        uuid.UUID | None,
        Query(
            description=(
                "Filtro opcional de barraca: para LOJA, lista os pedidos da barraca informada "
                "após validar vínculo com a loja (sem barraca_id, mantém o escopo padrão por "
                "vendedor_id); para ADMIN, filtra por qualquer barraca."
            )
        ),
    ] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> PedidoListResponse:
    if current_user.is_loja and barraca_id is not None:
        auth_header = request.headers.get("authorization", "")
        barracas_loja = await loja_client.listar_barracas_autorizadas(auth_header)
        if barraca_id not in barracas_loja:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Barraca não pertence à sua loja",
            )
        total, pedidos = await service.listar_pedidos_por_barraca(
            barraca_id=barraca_id,
            limit=limit,
            offset=offset,
        )
    elif current_user.is_admin and barraca_id is not None:
        total, pedidos = await service.listar_pedidos_por_barraca(
            barraca_id=barraca_id,
            limit=limit,
            offset=offset,
        )
    else:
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
