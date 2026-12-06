"""Cliente resiliente de emissão de eventos de auditoria (ADR-011 / Issue #63).

Envia eventos estruturados para o `servico-autenticacao` (`POST /audit/events`)
de forma **assíncrona, não-bloqueante e tolerante a falhas (best-effort /
fail-open)**: uma indisponibilidade ou timeout do coletor de auditoria **nunca**
pode impedir uma venda, alocação de cota ou sincronização offline.

Segurança:
- Autenticação serviço-a-serviço via `X-Internal-Audit-Token` (nunca envia JWT
  do usuário como credencial de serviço);
- Sanitização recursiva do campo `detalhes` removendo chaves sensíveis
  (`authorization`, `token`, `password`, `senha`, `secret`, etc.).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from typing import Any

import httpx

from app.auth.jwt import TokenPayload
from app.config import settings
from app.telemetry import get_correlation_id, get_request_id

logger = logging.getLogger(__name__)

_CHAVES_SENSIVEIS = frozenset(
    {
        "authorization",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "password",
        "senha",
        "senha_nova",
        "secret",
        "client_secret",
        "jwt_secret",
        "internal_audit_token",
        "x-internal-audit-token",
    }
)

# Conjunto global de tarefas em voo no processo (dimensionado para o singleton
# `get_audit_client()`), garantindo referência forte contra GC e drenagem limpa
# em `aguardar_auditorias()`.
_tarefas_auditoria: set[asyncio.Task[bool]] = set()


def sanitizar_detalhes(valor: Any) -> Any:
    """Remove recursivamente chaves sensíveis de payloads de auditoria."""
    if isinstance(valor, dict):
        return {
            str(k): sanitizar_detalhes(v)
            for k, v in valor.items()
            if str(k).strip().lower() not in _CHAVES_SENSIVEIS
        }
    if isinstance(valor, list):
        return [sanitizar_detalhes(item) for item in valor]
    return valor


async def aguardar_auditorias() -> None:
    """Aguarda emissões de auditoria em voo (shutdown gracioso e testes)."""
    while _tarefas_auditoria:
        await asyncio.gather(*list(_tarefas_auditoria), return_exceptions=True)
        await asyncio.sleep(0)


class AuditClient:
    """Emissor assíncrono best-effort para `POST {AUTH_SERVICE_URL}/audit/events`."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        internal_token: str | None = None,
        timeout_segundos: float | None = None,
        max_inflight: int | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = (base_url if base_url is not None else settings.auth_service_url).rstrip(
            "/"
        )
        self._internal_token = (
            internal_token if internal_token is not None else settings.internal_audit_token
        )
        self._timeout = (
            timeout_segundos if timeout_segundos is not None else settings.audit_timeout_segundos
        )
        limite = max_inflight if max_inflight is not None else settings.audit_max_inflight
        self._max_inflight = max(1, limite)
        self._external_client = http_client
        self._owned_client: httpx.AsyncClient | None = None

    def _obter_http_client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        if self._owned_client is None:
            self._owned_client = httpx.AsyncClient(timeout=self._timeout)
        return self._owned_client

    def montar_payload(
        self,
        *,
        actor: TokenPayload,
        acao: str,
        recurso_tipo: str | None = None,
        recurso_id: str | None = None,
        barraca_id: uuid.UUID | None = None,
        terminal_id: uuid.UUID | None = None,
        detalhes: dict[str, Any] | None = None,
        correlation_id: str | None = None,
        request_id: str | None = None,
        ip_origem: str | None = None,
        sucesso: bool = True,
    ) -> dict[str, Any]:
        """Monta o payload aderente a `AuditEventCreate` do `servico-autenticacao` (#62)."""
        corr = correlation_id or get_correlation_id()
        req = request_id or get_request_id()
        tenant = barraca_id if barraca_id is not None else actor.barraca_id
        return {
            "usuario_id": str(actor.vendedor_id),
            "actor_email": actor.actor_email,
            "actor_nome": actor.actor_nome,
            "oauth_provider": actor.oauth_provider,
            "role": actor.role,
            "barraca_id": str(tenant) if tenant is not None else None,
            "terminal_id": str(terminal_id) if terminal_id is not None else None,
            "servico_origem": "servico-pedidos",
            "acao": acao[:60],
            "recurso_tipo": recurso_tipo[:40] if recurso_tipo else None,
            "recurso_id": str(recurso_id)[:120] if recurso_id is not None else None,
            "detalhes": sanitizar_detalhes(detalhes or {}),
            "correlation_id": corr,
            "request_id": req,
            "ip_origem": ip_origem[:45] if ip_origem else None,
            "sucesso": sucesso,
        }

    async def registrar_evento(
        self,
        *,
        actor: TokenPayload,
        acao: str,
        recurso_tipo: str | None = None,
        recurso_id: str | None = None,
        barraca_id: uuid.UUID | None = None,
        terminal_id: uuid.UUID | None = None,
        detalhes: dict[str, Any] | None = None,
        correlation_id: str | None = None,
        request_id: str | None = None,
        ip_origem: str | None = None,
        sucesso: bool = True,
    ) -> bool:
        """Envia o evento ao `servico-autenticacao` (fail-open: nunca propaga exceção)."""
        try:
            token = (self._internal_token or settings.internal_audit_token).strip()
            if not token:
                logger.debug(
                    "Auditoria interna desabilitada (INTERNAL_AUDIT_TOKEN vazio): acao=%s recurso=%s",
                    acao,
                    recurso_id,
                )
                return False

            payload = self.montar_payload(
                actor=actor,
                acao=acao,
                recurso_tipo=recurso_tipo,
                recurso_id=recurso_id,
                barraca_id=barraca_id,
                terminal_id=terminal_id,
                detalhes=detalhes,
                correlation_id=correlation_id,
                request_id=request_id,
                ip_origem=ip_origem,
                sucesso=sucesso,
            )

            headers = {
                "Content-Type": "application/json",
                "X-Internal-Audit-Token": token,
            }
            if payload["correlation_id"]:
                headers["X-Correlation-ID"] = str(payload["correlation_id"])
            if payload["request_id"]:
                headers["X-Request-ID"] = str(payload["request_id"])

            client = self._obter_http_client()
            resp = await client.post(
                f"{self._base_url}/audit/events",
                json=payload,
                headers=headers,
                timeout=self._timeout,
            )
            if 200 <= resp.status_code < 300:
                logger.info(
                    "Evento de auditoria registrado: acao=%s recurso=%s:%s",
                    acao,
                    recurso_tipo or "-",
                    recurso_id or "-",
                )
                return True
            logger.warning(
                "Coletor de auditoria respondeu HTTP %s (acao=%s recurso=%s:%s payload=%s)",
                resp.status_code,
                acao,
                recurso_tipo or "-",
                recurso_id or "-",
                payload["detalhes"],
            )
            return False
        except Exception as exc:  # noqa: BLE001 - auditoria é estritamente fail-open
            logger.warning(
                "Falha ao enviar evento de auditoria (acao=%s recurso=%s:%s): %s",
                acao,
                recurso_tipo or "-",
                recurso_id or "-",
                exc,
            )
            return False

    def agendar_evento(self, **kwargs: Any) -> bool:
        """Agenda emissão em background sem bloquear a resposta HTTP da venda.

        Aplica limite global de tarefas em voo no processo (`_tarefas_auditoria`
        <= `_max_inflight`, pensado para a instância singleton de `get_audit_client()`)
        para evitar crescimento ilimitado de memória sob sobrecarga (fail-open).
        """
        try:
            if len(_tarefas_auditoria) >= self._max_inflight:
                logger.warning(
                    "Fila de tarefas de auditoria saturada (%d/%d); evento descartado fail-open: acao=%s",
                    len(_tarefas_auditoria),
                    self._max_inflight,
                    kwargs.get("acao", "-"),
                )
                return False
            if "correlation_id" not in kwargs or kwargs["correlation_id"] is None:
                kwargs["correlation_id"] = get_correlation_id()
            if "request_id" not in kwargs or kwargs["request_id"] is None:
                kwargs["request_id"] = get_request_id()
            tarefa = asyncio.create_task(self.registrar_evento(**kwargs))
            _tarefas_auditoria.add(tarefa)
            tarefa.add_done_callback(_tarefas_auditoria.discard)
            return True
        except Exception as exc:  # noqa: BLE001 - agendamento também é fail-open
            logger.warning(
                "Falha ao agendar tarefa de auditoria (acao=%s): %s",
                kwargs.get("acao", "-"),
                exc,
            )
            return False

    async def close(self) -> None:
        await aguardar_auditorias()
        if self._owned_client is not None:
            await self._owned_client.aclose()
            self._owned_client = None


_audit_client: AuditClient | None = None


def get_audit_client() -> AuditClient:
    global _audit_client
    if _audit_client is None:
        _audit_client = AuditClient()
    return _audit_client
