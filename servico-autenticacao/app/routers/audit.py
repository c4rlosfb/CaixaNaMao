"""Endpoints de auditoria (issue #62): ingestão interna e consulta RBAC."""

from __future__ import annotations

import hmac
import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import get_read_session
from app.deps import get_current_user, get_sessao
from app.models.entities import AuditLog, Barraca, Usuario
from app.schemas import (
    AuditEventCreate,
    AuditEventResponse,
    AuditLogListResponse,
    AuditLogResponse,
    ServicoOrigem,
)
from app.telemetry import (
    CORRELATION_ID_HTTP_HEADER,
    REQUEST_ID_HTTP_HEADER,
    get_correlation_id,
    get_request_id,
)
from app.utils import como_utc

router = APIRouter(prefix="/audit", tags=["audit"])

SessaoDep = Annotated[AsyncSession, Depends(get_sessao)]
SessaoLeituraDep = Annotated[AsyncSession, Depends(get_read_session)]
UsuarioDep = Annotated[Usuario, Depends(get_current_user)]


def _uuid_ou_none(valor: str | uuid.UUID | None) -> uuid.UUID | None:
    if isinstance(valor, uuid.UUID):
        return valor
    if not valor:
        return None
    try:
        return uuid.UUID(str(valor))
    except (ValueError, AttributeError, TypeError):
        return None


async def exigir_token_interno(
    x_internal_audit_token: Annotated[
        str | None, Header(alias="X-Internal-Audit-Token")
    ] = None,
    authorization: Annotated[str | None, Header()] = None,
) -> None:
    """Autoriza chamadas serviço-a-serviço por token interno (constant-time).

    Aceita `X-Internal-Audit-Token` ou `Authorization: Bearer <token>` para
    facilitar o cliente HTTP dos serviços de pedidos/estoque. Nunca usa o JWT
    de usuário neste endpoint: o token é um segredo de serviço.
    """
    esperado = settings.internal_audit_token.strip()
    if not esperado:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Auditoria interna não configurada (INTERNAL_AUDIT_TOKEN ausente)",
        )

    recebido = (x_internal_audit_token or "").strip()
    if not recebido and authorization and authorization.lower().startswith("bearer "):
        recebido = authorization[7:].strip()
    if not recebido or not hmac.compare_digest(recebido, esperado):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Credencial interna de auditoria inválida",
            headers={"WWW-Authenticate": "Bearer"},
        )


@router.post(
    "/events",
    response_model=AuditEventResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Ingestão interna de eventos de auditoria (serviço-a-serviço)",
)
async def ingerir_evento(
    dados: AuditEventCreate,
    request: Request,
    sessao: SessaoDep,
    _token: Annotated[None, Depends(exigir_token_interno)],
) -> AuditEventResponse:
    """Persiste um evento de outro microsserviço após validar o token interno."""
    if dados.usuario_id is not None:
        if await sessao.get(Usuario, dados.usuario_id) is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="usuario_id informado não existe",
            )

    evento = AuditLog(
        usuario_id=dados.usuario_id,
        actor_email=dados.actor_email[:320] if dados.actor_email else None,
        actor_nome=dados.actor_nome[:120] if dados.actor_nome else None,
        oauth_provider=dados.oauth_provider,
        role=dados.role,
        barraca_id=dados.barraca_id,
        loja_id=dados.loja_id,
        terminal_id=dados.terminal_id,
        servico_origem=dados.servico_origem,
        acao=dados.acao[:60],
        recurso_tipo=dados.recurso_tipo[:40] if dados.recurso_tipo else None,
        recurso_id=dados.recurso_id[:120] if dados.recurso_id else None,
        detalhes=dados.detalhes,
        correlation_id=dados.correlation_id
        or _uuid_ou_none(get_correlation_id())
        or _uuid_ou_none(request.headers.get(CORRELATION_ID_HTTP_HEADER)),
        request_id=dados.request_id
        or _uuid_ou_none(get_request_id())
        or _uuid_ou_none(request.headers.get(REQUEST_ID_HTTP_HEADER)),
        ip_origem=(dados.ip_origem or (request.client.host if request.client else None)),
        sucesso=dados.sucesso,
    )
    sessao.add(evento)
    await sessao.flush()
    return AuditEventResponse(id=evento.id, criado_em=evento.criado_em, sucesso=evento.sucesso)


@router.get(
    "/acoes",
    response_model=AuditLogListResponse,
    summary="Consulta a trilha de auditoria (ADMIN global; LOJA da própria loja; BARRACA do próprio tenant)",
)
async def listar_acoes(
    usuario: UsuarioDep,
    sessao: SessaoLeituraDep,
    usuario_id: Annotated[uuid.UUID | None, Query()] = None,
    actor_email: Annotated[str | None, Query(max_length=320)] = None,
    barraca_id: Annotated[uuid.UUID | None, Query()] = None,
    loja_id: Annotated[uuid.UUID | None, Query()] = None,
    acao: Annotated[str | None, Query(max_length=60)] = None,
    servico_origem: Annotated[ServicoOrigem | None, Query()] = None,
    correlation_id: Annotated[uuid.UUID | None, Query()] = None,
    data_inicio: Annotated[datetime | None, Query()] = None,
    data_fim: Annotated[datetime | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AuditLogListResponse:
    """Lista eventos com isolamento rigoroso por tenant.

    - `BARRACA`: só o próprio `barraca_id` (query param ignorado, como na v1).
    - `LOJA`: própria loja e barracas dela; qualquer recurso de outra loja
      responde 403 em vez de vazar ou mascarar o erro.
    - `ADMIN`: trilha completa, com filtros opcionais de barraca/loja.
    """
    filtros = []
    if usuario.role == "BARRACA":
        # Ignora qualquer barraca_id vindo da query: o tenant do JWT manda.
        filtros.append(AuditLog.barraca_id == usuario.barraca_id)
    elif usuario.role == "LOJA":
        if loja_id is not None and loja_id != usuario.loja_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Consulta de auditoria restrita à própria loja",
            )
        if barraca_id is not None:
            alvo = await sessao.get(Barraca, barraca_id)
            if alvo is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Barraca não encontrada",
                )
            if alvo.loja_id != usuario.loja_id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Barraca pertence a outra loja",
                )
            filtros.append(AuditLog.barraca_id == barraca_id)
        else:
            barracas_da_loja = select(Barraca.id).where(
                Barraca.loja_id == usuario.loja_id
            )
            filtros.append(
                or_(
                    AuditLog.loja_id == usuario.loja_id,
                    AuditLog.barraca_id.in_(barracas_da_loja),
                )
            )
    else:
        if barraca_id is not None:
            filtros.append(AuditLog.barraca_id == barraca_id)
        if loja_id is not None:
            # O filtro por loja também inclui eventos das barracas dela: os
            # serviços de pedidos/estoque gravam barraca_id sem loja_id.
            barracas_da_loja = select(Barraca.id).where(Barraca.loja_id == loja_id)
            filtros.append(
                or_(
                    AuditLog.loja_id == loja_id,
                    AuditLog.barraca_id.in_(barracas_da_loja),
                )
            )

    if usuario_id is not None:
        filtros.append(AuditLog.usuario_id == usuario_id)
    if actor_email:
        filtros.append(AuditLog.actor_email.ilike(f"%{actor_email.strip()}%"))
    if acao:
        filtros.append(AuditLog.acao == acao)
    if servico_origem:
        filtros.append(AuditLog.servico_origem == servico_origem)
    if correlation_id is not None:
        filtros.append(AuditLog.correlation_id == correlation_id)
    if data_inicio is not None:
        filtros.append(AuditLog.criado_em >= como_utc(data_inicio))
    if data_fim is not None:
        filtros.append(AuditLog.criado_em <= como_utc(data_fim))

    base = select(AuditLog)
    if filtros:
        base = base.where(*filtros)

    total = (
        await sessao.execute(select(func.count()).select_from(base.subquery()))
    ).scalar_one()
    resultado = await sessao.execute(
        base.order_by(AuditLog.criado_em.desc()).limit(limit).offset(offset)
    )
    return AuditLogListResponse(
        total=total,
        limit=limit,
        offset=offset,
        itens=[AuditLogResponse.model_validate(evento) for evento in resultado.scalars().all()],
    )
