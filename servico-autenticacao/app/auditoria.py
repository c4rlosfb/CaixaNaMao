"""Registro central de auditoria do servico-autenticacao (issue #62)."""

from __future__ import annotations

import uuid
from typing import Any

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.entities import AuditLog, Usuario
from app.telemetry import get_correlation_id, get_request_id, validar_uuid


def _uuid_ou_none(valor: str | uuid.UUID | None) -> uuid.UUID | None:
    if isinstance(valor, uuid.UUID):
        return valor
    if not valor:
        return None
    try:
        return uuid.UUID(str(valor))
    except (ValueError, AttributeError, TypeError):
        return None


def _terminal_do_request(request: Request | None) -> uuid.UUID | None:
    if request is None:
        return None
    bruto = request.headers.get("X-Terminal-ID")
    valido = validar_uuid(bruto)
    return _uuid_ou_none(valido)


def _ip_do_request(request: Request | None) -> str | None:
    if request is None or request.client is None:
        return None
    return request.client.host[:45]


async def registrar_auditoria(
    sessao: AsyncSession,
    *,
    acao: str,
    servico_origem: str = "servico-autenticacao",
    sucesso: bool = True,
    usuario: Usuario | None = None,
    actor_email: str | None = None,
    actor_nome: str | None = None,
    oauth_provider: str | None = None,
    role: str | None = None,
    barraca_id: uuid.UUID | None = None,
    loja_id: uuid.UUID | None = None,
    terminal_id: uuid.UUID | None = None,
    recurso_tipo: str | None = None,
    recurso_id: str | None = None,
    detalhes: dict[str, Any] | None = None,
    request: Request | None = None,
    correlation_id: str | uuid.UUID | None = None,
    request_id: str | uuid.UUID | None = None,
    ip_origem: str | None = None,
) -> AuditLog:
    """Adiciona um evento append-only à sessão (o commit é do chamador)."""
    if usuario is not None:
        actor_email = actor_email or usuario.email
        actor_nome = actor_nome or usuario.nome
        oauth_provider = oauth_provider or usuario.oauth_provider or "local"
        role = role or usuario.role
        barraca_id = barraca_id if barraca_id is not None else usuario.barraca_id
        loja_id = loja_id if loja_id is not None else usuario.loja_id

    evento = AuditLog(
        usuario_id=usuario.id if usuario is not None else None,
        actor_email=actor_email[:320] if actor_email else None,
        actor_nome=actor_nome[:120] if actor_nome else None,
        oauth_provider=oauth_provider[:20] if oauth_provider else None,
        role=role[:10] if role else None,
        barraca_id=barraca_id,
        loja_id=loja_id,
        terminal_id=terminal_id or _terminal_do_request(request),
        servico_origem=servico_origem[:30],
        acao=acao[:60],
        recurso_tipo=recurso_tipo[:40] if recurso_tipo else None,
        recurso_id=recurso_id[:120] if recurso_id else None,
        detalhes=detalhes or {},
        correlation_id=_uuid_ou_none(correlation_id or get_correlation_id()),
        request_id=_uuid_ou_none(request_id or get_request_id()),
        ip_origem=(ip_origem or _ip_do_request(request) or None),
        sucesso=sucesso,
    )
    sessao.add(evento)
    await sessao.flush()
    return evento


async def registrar_falha_login(
    sessao: AsyncSession,
    *,
    motivo: str,
    request: Request | None = None,
    usuario: Usuario | None = None,
    login: str | None = None,
    provider: str | None = None,
) -> None:
    """Grava e **commita** uma falha de autenticação antes de levantar 401/403.

    O `get_sessao` faz rollback quando o handler levanta HTTPException; sem o
    commit explícito o evento de segurança se perderia.
    """
    detalhes: dict[str, Any] = {"motivo": motivo}
    if login:
        detalhes["login"] = login[:80]
    await registrar_auditoria(
        sessao,
        acao="LOGIN_FALHA",
        servico_origem="servico-autenticacao",
        sucesso=False,
        usuario=usuario,
        actor_email=usuario.email if usuario is not None else None,
        oauth_provider=provider or (usuario.oauth_provider if usuario is not None else None),
        detalhes=detalhes,
        request=request,
    )
    await sessao.commit()
