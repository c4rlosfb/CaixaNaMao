"""Cliente resiliente de emissão de eventos de auditoria (ADR-011 / Issues #63 e #95).

Publica eventos estruturados na fila AWS SQS `caixanamao-auditoria-eventos` de forma
**assíncrona, não-bloqueante e tolerante a falhas (best-effort / fail-open)**,
mantendo fallback automático via HTTP (`POST {AUTH_SERVICE_URL}/audit/events`)
quando o SQS de auditoria não estiver configurado ou disponível.

Segurança:
- No fallback HTTP, autentica serviço-a-serviço via `X-Internal-Audit-Token`;
- Sanitização recursiva do campo `detalhes` removendo chaves sensíveis
  (`authorization`, `token`, `password`, `senha`, `secret`, etc.).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from datetime import datetime, timezone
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
    """Emissor assíncrono best-effort para SQS (`caixanamao-auditoria-eventos`) com fallback HTTP."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        internal_token: str | None = None,
        timeout_segundos: float | None = None,
        max_inflight: int | None = None,
        http_client: httpx.AsyncClient | None = None,
        sqs_queue_name: str | None = None,
        sqs_client: Any | None = None,
        sqs_habilitado: bool | None = None,
        endpoint_url: str | None = None,
        region_name: str | None = None,
        aws_access_key_id: str | None = None,
        aws_secret_access_key: str | None = None,
        aws_session_token: str | None = None,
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

        raw_queue = (
            sqs_queue_name if sqs_queue_name is not None else settings.sqs_queue_auditoria
        )
        self._sqs_queue_name = (raw_queue or "").strip()
        self._injected_sqs = sqs_client
        self._owned_sqs: Any | None = None
        self._sqs_queue_url: str | None = None

        raw_ep = endpoint_url if endpoint_url is not None else settings.aws_endpoint_url
        self._endpoint_url = raw_ep.strip() if raw_ep and raw_ep.strip() else None
        self._region_name = region_name or settings.aws_default_region
        self._aws_access_key_id = (
            aws_access_key_id
            if aws_access_key_id is not None
            else settings.aws_access_key_id
        )
        self._aws_secret_access_key = (
            aws_secret_access_key
            if aws_secret_access_key is not None
            else settings.aws_secret_access_key
        )
        self._aws_session_token = (
            aws_session_token
            if aws_session_token is not None
            else settings.aws_session_token
        )
        self._sqs_habilitado_override = (
            sqs_habilitado
            if sqs_habilitado is not None
            else settings.sqs_auditoria_habilitado
        )

    @property
    def sqs_configurado(self) -> bool:
        """Indica se o envio primário de auditoria via fila SQS está habilitado."""
        if not self._sqs_queue_name:
            return False
        if self._injected_sqs is not None:
            return True
        if self._sqs_habilitado_override is not None:
            return bool(self._sqs_habilitado_override)
        if self._external_client is not None:
            return False
        return bool(
            self._endpoint_url
            or (self._aws_access_key_id and self._aws_access_key_id.strip())
            or os.path.exists("/.dockerenv")
        )

    def _obter_sqs_client(self) -> Any:
        if self._injected_sqs is not None:
            return self._injected_sqs
        if self._owned_sqs is None:
            import boto3
            from botocore.config import Config

            kwargs: dict[str, Any] = {
                "region_name": self._region_name,
                "config": Config(
                    connect_timeout=2.0,
                    read_timeout=2.0,
                    retries={"max_attempts": 1, "mode": "standard"},
                ),
            }
            if self._endpoint_url:
                kwargs["endpoint_url"] = self._endpoint_url
                kwargs["aws_access_key_id"] = self._aws_access_key_id or "test"
                kwargs["aws_secret_access_key"] = self._aws_secret_access_key or "test"
            elif (
                self._aws_access_key_id
                and self._aws_secret_access_key
                and self._aws_access_key_id != "test"
                and self._aws_secret_access_key != "test"
            ):
                kwargs["aws_access_key_id"] = self._aws_access_key_id
                kwargs["aws_secret_access_key"] = self._aws_secret_access_key
                if self._aws_session_token:
                    kwargs["aws_session_token"] = self._aws_session_token
            self._owned_sqs = boto3.client("sqs", **kwargs)
        return self._owned_sqs

    def _obter_sqs_queue_url(self, sqs: Any) -> str:
        if self._sqs_queue_url is not None:
            return self._sqs_queue_url
        from botocore.exceptions import ClientError

        try:
            resp = sqs.get_queue_url(QueueName=self._sqs_queue_name)
            self._sqs_queue_url = str(resp["QueueUrl"])
            return self._sqs_queue_url
        except ClientError as exc:
            codigo = exc.response.get("Error", {}).get("Code", "")
            if (
                codigo in ("AWS.SimpleQueueService.NonExistentQueue", "QueueDoesNotExist")
                and settings.sqs_auto_create_queues
                and bool(self._endpoint_url)
            ):
                dlq_name = f"{self._sqs_queue_name}-dlq"
                dlq_url = str(
                    sqs.create_queue(
                        QueueName=dlq_name,
                        Attributes={"MessageRetentionPeriod": "345600"},
                    )["QueueUrl"]
                )
                dlq_arn = sqs.get_queue_attributes(
                    QueueUrl=dlq_url,
                    AttributeNames=["QueueArn"],
                )["Attributes"]["QueueArn"]
                redrive = json.dumps(
                    {"deadLetterTargetArn": dlq_arn, "maxReceiveCount": "3"}
                )
                created = sqs.create_queue(
                    QueueName=self._sqs_queue_name,
                    Attributes={
                        "MessageRetentionPeriod": "345600",
                        "RedrivePolicy": redrive,
                    },
                )
                self._sqs_queue_url = str(created["QueueUrl"])
                return self._sqs_queue_url
            raise

    def _publicar_sqs_sync(self, payload: dict[str, Any]) -> bool:
        event_id = str(uuid.uuid4())
        corr_id = str(payload.get("correlation_id") or get_correlation_id() or uuid.uuid4())
        req_id = str(payload.get("request_id") or get_request_id() or uuid.uuid4())
        envelope = {
            **payload,
            "event_id": event_id,
            "event_type": "AuditEvent",
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "payload": payload,
        }
        sqs = self._obter_sqs_client()
        queue_url = self._obter_sqs_queue_url(sqs)
        sqs.send_message(
            QueueUrl=queue_url,
            MessageBody=json.dumps(envelope, default=str),
            MessageAttributes={
                "event_id": {"DataType": "String", "StringValue": event_id},
                "correlation_id": {"DataType": "String", "StringValue": corr_id},
                "request_id": {"DataType": "String", "StringValue": req_id},
                "servico_origem": {
                    "DataType": "String",
                    "StringValue": str(payload.get("servico_origem") or "servico-pedidos"),
                },
                "acao": {
                    "DataType": "String",
                    "StringValue": str(payload.get("acao") or "-"),
                },
            },
        )
        return True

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

    async def _enviar_fallback_http(
        self,
        payload: dict[str, Any],
        *,
        acao: str,
        recurso_tipo: str | None,
        recurso_id: str | None,
    ) -> bool:
        token = (self._internal_token or settings.internal_audit_token).strip()
        if not token:
            logger.debug(
                "Auditoria HTTP desabilitada (INTERNAL_AUDIT_TOKEN vazio): acao=%s recurso=%s",
                acao,
                recurso_id,
            )
            return False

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
                "Evento de auditoria registrado via HTTP: acao=%s recurso=%s:%s",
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
        """Publica o evento na fila SQS de auditoria (ou fallback HTTP `/audit/events`, fail-open)."""
        try:
            usar_sqs = self.sqs_configurado
            token = (self._internal_token or settings.internal_audit_token).strip()
            if not usar_sqs and not token:
                logger.debug(
                    "Auditoria interna desabilitada (SQS inativo e INTERNAL_AUDIT_TOKEN vazio): acao=%s recurso=%s",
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

            if usar_sqs:
                try:
                    from botocore.exceptions import BotoCoreError, ClientError

                    sqs_errors: tuple[type[BaseException], ...] = (BotoCoreError, ClientError)
                except ImportError:
                    # Permite executar com `sqs_client` injetado mesmo em ambientes sem boto3.
                    sqs_errors = ()

                try:
                    await asyncio.to_thread(self._publicar_sqs_sync, payload)
                    logger.info(
                        "Evento de auditoria publicado no SQS (%s): acao=%s recurso=%s:%s",
                        self._sqs_queue_name,
                        acao,
                        recurso_tipo or "-",
                        recurso_id or "-",
                    )
                    return True
                except (OSError, RuntimeError, *sqs_errors) as exc:
                    self._sqs_queue_url = None
                    logger.warning(
                        "Falha ao publicar auditoria no SQS %s (acao=%s recurso=%s:%s): %s",
                        self._sqs_queue_name,
                        acao,
                        recurso_tipo or "-",
                        recurso_id or "-",
                        exc,
                    )
                    if not token:
                        return False

            return await self._enviar_fallback_http(
                payload,
                acao=acao,
                recurso_tipo=recurso_tipo,
                recurso_id=recurso_id,
            )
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
        """Agenda emissão em background sem bloquear a resposta HTTP da venda."""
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
