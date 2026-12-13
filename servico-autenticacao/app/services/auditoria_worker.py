"""Consumidor SQS de eventos de auditoria (issue #96).

A fila ``caixanamao-auditoria-eventos`` desacopla os microsserviços produtores
do ``servico-autenticacao``: o evento é publicado antes da persistência e o
worker em background grava em ``audit_logs``. O endpoint HTTP
``POST /audit/events`` continua ativo como fallback retrocompatível.

Idempotência: o ``event_id`` do envelope SQS vira a chave primária do
``AuditLog``. Uma reentrega (at-least-once) encontra o ID existente e é
descartada sem duplicar a trilha.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import datetime, timezone
from enum import Enum
from typing import Any, Protocol, runtime_checkable

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import AsyncSessionFactory
from app.models.entities import AuditLog, Usuario
from app.schemas import AuditEventCreate
from app.utils import utcnow

logger = logging.getLogger(__name__)

RETENCAO_PADRAO_SQS = "345600"
MAX_RECEIVE_COUNT_DLQ = 3


class ResultadoAuditoria(str, Enum):
    """Resultado do processamento de uma mensagem (define se haverá ACK)."""

    GRAVADO = "GRAVADO"
    DUPLICADO = "DUPLICADO"
    ERRO_TRANSITORIO = "ERRO_TRANSITORIO"
    ERRO_PERSISTENTE = "ERRO_PERSISTENTE"


@runtime_checkable
class AuditoriaSQSAdapter(Protocol):
    """Interface de leitura/ACK da fila de auditoria (permite fake nos testes)."""

    def obter_ou_garantir_url(self, queue_name: str) -> str: ...

    def receber_mensagens(
        self,
        queue_url: str,
        *,
        max_messages: int,
        wait_time_seconds: int,
        visibility_timeout: int,
    ) -> list[dict[str, Any]]: ...

    def deletar_mensagem(self, queue_url: str, receipt_handle: str) -> None: ...


class Boto3AuditoriaSQSAdapter:
    """Adaptador ``boto3`` para consumir ``caixanamao-auditoria-eventos``."""

    def __init__(
        self,
        *,
        region_name: str | None = None,
        endpoint_url: str | None = None,
        aws_access_key_id: str | None = None,
        aws_secret_access_key: str | None = None,
        aws_session_token: str | None = None,
        wait_time_seconds: int = 10,
        auto_create_queues: bool = True,
    ) -> None:
        regiao = region_name or settings.aws_default_region
        raw_ep = endpoint_url if endpoint_url is not None else settings.aws_endpoint_url
        self._endpoint_url = raw_ep.strip() if raw_ep and raw_ep.strip() else None
        self._auto_create_queues = auto_create_queues

        access_key = (
            aws_access_key_id
            if aws_access_key_id is not None
            else settings.aws_access_key_id
        )
        secret_key = (
            aws_secret_access_key
            if aws_secret_access_key is not None
            else settings.aws_secret_access_key
        )
        session_token = (
            aws_session_token
            if aws_session_token is not None
            else settings.aws_session_token
        )

        kwargs: dict[str, Any] = {
            "region_name": regiao,
            "config": Config(
                connect_timeout=3.0,
                read_timeout=max(5.0, float(wait_time_seconds) + 5.0),
                retries={"max_attempts": 2, "mode": "standard"},
            ),
        }
        if self._endpoint_url:
            kwargs["endpoint_url"] = self._endpoint_url
            kwargs["aws_access_key_id"] = access_key or "test"
            kwargs["aws_secret_access_key"] = secret_key or "test"
        elif (
            access_key
            and secret_key
            and access_key != "test"
            and secret_key != "test"
        ):
            # Em AWS real, aceita credenciais explícitas (inclui AWS Academy);
            # sem elas o boto3 delega à IAM Role da instância.
            kwargs["aws_access_key_id"] = access_key
            kwargs["aws_secret_access_key"] = secret_key
            if session_token:
                kwargs["aws_session_token"] = session_token

        self._client = boto3.client("sqs", **kwargs)

    def obter_ou_garantir_url(self, queue_name: str) -> str:
        try:
            resp = self._client.get_queue_url(QueueName=queue_name)
            return str(resp["QueueUrl"])
        except ClientError as exc:
            codigo = exc.response.get("Error", {}).get("Code", "")
            if (
                codigo in ("AWS.SimpleQueueService.NonExistentQueue", "QueueDoesNotExist")
                and self._auto_create_queues
                and bool(self._endpoint_url)
            ):
                dlq_name = f"{queue_name}-dlq"
                dlq_url = str(
                    self._client.create_queue(
                        QueueName=dlq_name,
                        Attributes={"MessageRetentionPeriod": RETENCAO_PADRAO_SQS},
                    )["QueueUrl"]
                )
                dlq_arn = self._client.get_queue_attributes(
                    QueueUrl=dlq_url,
                    AttributeNames=["QueueArn"],
                )["Attributes"]["QueueArn"]
                redrive = json.dumps(
                    {
                        "deadLetterTargetArn": dlq_arn,
                        "maxReceiveCount": str(MAX_RECEIVE_COUNT_DLQ),
                    }
                )
                created = self._client.create_queue(
                    QueueName=queue_name,
                    Attributes={
                        "MessageRetentionPeriod": RETENCAO_PADRAO_SQS,
                        "RedrivePolicy": redrive,
                    },
                )
                return str(created["QueueUrl"])
            raise

    def receber_mensagens(
        self,
        queue_url: str,
        *,
        max_messages: int,
        wait_time_seconds: int,
        visibility_timeout: int,
    ) -> list[dict[str, Any]]:
        resp = self._client.receive_message(
            QueueUrl=queue_url,
            MaxNumberOfMessages=max_messages,
            WaitTimeSeconds=wait_time_seconds,
            VisibilityTimeout=visibility_timeout,
            MessageAttributeNames=["All"],
            AttributeNames=["ApproximateReceiveCount"],
        )
        return list(resp.get("Messages", []))

    def deletar_mensagem(self, queue_url: str, receipt_handle: str) -> None:
        self._client.delete_message(QueueUrl=queue_url, ReceiptHandle=receipt_handle)


def ambiente_sqs_disponivel() -> bool:
    """True quando há LocalStack, credenciais AWS explícitas ou runtime em container."""
    return bool(
        (settings.aws_endpoint_url and settings.aws_endpoint_url.strip())
        or (settings.aws_access_key_id and settings.aws_access_key_id.strip())
        or os.path.exists("/.dockerenv")
    )


def _data_evento(valor: Any) -> datetime:
    """Usa o timestamp do envelope quando válido; senão, o instante da gravação."""
    if isinstance(valor, str) and valor.strip():
        try:
            data = datetime.fromisoformat(valor.replace("Z", "+00:00"))
            return data if data.tzinfo is not None else data.replace(tzinfo=timezone.utc)
        except ValueError:
            pass
    return utcnow()


class AuditoriaWorker:
    """Consumidor em background da fila ``caixanamao-auditoria-eventos``."""

    def __init__(
        self,
        *,
        adapter: AuditoriaSQSAdapter | None = None,
        queue_name: str | None = None,
        session_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]] | None = None,
        max_messages: int | None = None,
        wait_time_seconds: int | None = None,
        visibility_timeout: int | None = None,
        backoff_inicial_segundos: float = 1.0,
        backoff_max_segundos: float = 30.0,
    ) -> None:
        self._queue_name = queue_name or settings.sqs_queue_auditoria
        self._wait_time = (
            wait_time_seconds
            if wait_time_seconds is not None
            else settings.sqs_auditoria_wait_time_seconds
        )
        self._max_messages = (
            max_messages if max_messages is not None else settings.sqs_auditoria_max_messages
        )
        self._visibility_timeout = (
            visibility_timeout
            if visibility_timeout is not None
            else settings.sqs_auditoria_visibility_timeout
        )
        self._adapter = adapter or Boto3AuditoriaSQSAdapter(
            wait_time_seconds=self._wait_time,
            auto_create_queues=settings.sqs_auto_create_queues,
        )
        self._session_factory = session_factory or AsyncSessionFactory
        self._backoff_inicial = backoff_inicial_segundos
        self._backoff_max = backoff_max_segundos

        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._queue_url: str | None = None
        self._conectada = False
        self._ultimo_poll_em: str | None = None
        self._ultimo_erro: str | None = None
        self._contadores = {
            "gravados": 0,
            "duplicados": 0,
            "falhas": 0,
        }

    @property
    def ativo(self) -> bool:
        return self._task is not None and not self._task.done()

    def status(self) -> dict[str, Any]:
        return {
            "ativo": self.ativo,
            "fila": self._queue_name,
            "conectada": self._conectada,
            "ultimo_poll_em": self._ultimo_poll_em,
            "ultimo_erro": self._ultimo_erro,
            "contadores": dict(self._contadores),
        }

    async def iniciar(self) -> None:
        if self.ativo:
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(
            self._loop(),
            name=f"sqs-auditoria-{self._queue_name}",
        )
        logger.info("AuditoriaWorker iniciado para a fila %s", self._queue_name)

    async def parar(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        logger.info("AuditoriaWorker encerrado graciosamente.")

    @staticmethod
    def _extrair_evento(
        mensagem_sqs: dict[str, Any],
    ) -> tuple[dict[str, Any], uuid.UUID, Any]:
        """Extrai payload/event_id/timestamp do envelope publicado pelo AuditClient."""
        corpo = json.loads(str(mensagem_sqs.get("Body") or ""))
        if not isinstance(corpo, dict):
            raise ValueError("Corpo da mensagem SQS deve ser um objeto JSON")

        payload = corpo.get("payload")
        if not isinstance(payload, dict):
            payload = corpo

        attrs = mensagem_sqs.get("MessageAttributes") or {}
        event_id_attr = (attrs.get("event_id") or {}).get("StringValue")
        event_id_bruto = corpo.get("event_id") or payload.get("event_id") or event_id_attr
        if not event_id_bruto:
            raise ValueError("event_id ausente no envelope de auditoria")

        return payload, uuid.UUID(str(event_id_bruto)), corpo.get("timestamp")

    async def processar_mensagem(self, mensagem_sqs: dict[str, Any]) -> ResultadoAuditoria:
        """Valida, grava de forma idempotente e classifica a mensagem."""
        try:
            payload, event_id, timestamp = self._extrair_evento(mensagem_sqs)
            dados = AuditEventCreate.model_validate(payload)
        except (KeyError, ValueError, TypeError, ValidationError, json.JSONDecodeError) as exc:
            self._contadores["falhas"] += 1
            logger.error(
                "Mensagem inválida em %s (seguirá para retry/DLQ): %s",
                self._queue_name,
                exc,
            )
            return ResultadoAuditoria.ERRO_PERSISTENTE

        try:
            async with self._session_factory() as sessao:
                if await sessao.get(AuditLog, event_id) is not None:
                    self._contadores["duplicados"] += 1
                    logger.info("Evento de auditoria já gravado (event_id=%s); descartando", event_id)
                    return ResultadoAuditoria.DUPLICADO

                if dados.usuario_id is not None and await sessao.get(Usuario, dados.usuario_id) is None:
                    self._contadores["falhas"] += 1
                    logger.error(
                        "Evento de auditoria %s referencia usuario_id inexistente (%s)",
                        event_id,
                        dados.usuario_id,
                    )
                    return ResultadoAuditoria.ERRO_PERSISTENTE

                evento = AuditLog(
                    id=event_id,
                    usuario_id=dados.usuario_id,
                    actor_email=dados.actor_email[:320] if dados.actor_email else None,
                    actor_nome=dados.actor_nome[:120] if dados.actor_nome else None,
                    oauth_provider=dados.oauth_provider,
                    role=dados.role,
                    barraca_id=dados.barraca_id,
                    loja_id=dados.loja_id,
                    terminal_id=dados.terminal_id,
                    servico_origem=str(dados.servico_origem),
                    acao=dados.acao[:60],
                    recurso_tipo=dados.recurso_tipo[:40] if dados.recurso_tipo else None,
                    recurso_id=dados.recurso_id[:120] if dados.recurso_id else None,
                    detalhes=dados.detalhes or {},
                    correlation_id=dados.correlation_id,
                    request_id=dados.request_id,
                    ip_origem=dados.ip_origem,
                    sucesso=dados.sucesso,
                    criado_em=_data_evento(timestamp),
                )
                sessao.add(evento)
                try:
                    await sessao.commit()
                except IntegrityError:
                    # Corrida entre duas réplicas consumindo o mesmo event_id.
                    await sessao.rollback()
                    self._contadores["duplicados"] += 1
                    logger.info(
                        "Evento de auditoria %s gravado por outro consumidor; descartando",
                        event_id,
                    )
                    return ResultadoAuditoria.DUPLICADO
                except SQLAlchemyError:
                    await sessao.rollback()
                    raise
        except SQLAlchemyError as exc:
            self._contadores["falhas"] += 1
            logger.warning(
                "Falha transitória ao gravar auditoria (event_id=%s): %s",
                event_id,
                exc,
            )
            return ResultadoAuditoria.ERRO_TRANSITORIO
        except Exception as exc:  # noqa: BLE001 - sem ACK: SQS retenta e envia à DLQ
            self._contadores["falhas"] += 1
            logger.exception(
                "Erro inesperado ao consumir auditoria (event_id=%s): %s",
                event_id,
                exc,
            )
            return ResultadoAuditoria.ERRO_TRANSITORIO

        self._contadores["gravados"] += 1
        logger.info("Evento de auditoria gravado via SQS: event_id=%s acao=%s", event_id, dados.acao)
        return ResultadoAuditoria.GRAVADO

    async def consumir_ciclo(self) -> int:
        """Executa um ciclo de polling, processamento e ACK condicional."""
        if self._queue_url is None:
            self._queue_url = await asyncio.to_thread(
                self._adapter.obter_ou_garantir_url, self._queue_name
            )

        mensagens = await asyncio.to_thread(
            self._adapter.receber_mensagens,
            self._queue_url,
            max_messages=self._max_messages,
            wait_time_seconds=self._wait_time,
            visibility_timeout=self._visibility_timeout,
        )
        self._conectada = True
        self._ultimo_erro = None
        self._ultimo_poll_em = datetime.now(timezone.utc).isoformat()

        for msg in mensagens:
            resultado = await self.processar_mensagem(msg)
            if resultado in (ResultadoAuditoria.GRAVADO, ResultadoAuditoria.DUPLICADO):
                receipt = msg.get("ReceiptHandle")
                if receipt:
                    try:
                        await asyncio.to_thread(
                            self._adapter.deletar_mensagem,
                            self._queue_url,
                            str(receipt),
                        )
                    except (BotoCoreError, ClientError, OSError) as exc:
                        logger.warning(
                            "Falha ao fazer ACK da auditoria em %s (idempotência protegerá o retry): %s",
                            self._queue_name,
                            exc,
                        )
        return len(mensagens)

    async def _loop(self) -> None:
        backoff = self._backoff_inicial
        while not self._stop_event.is_set():
            try:
                await self.consumir_ciclo()
                backoff = self._backoff_inicial
            except asyncio.CancelledError:
                raise
            except (BotoCoreError, ClientError, OSError, RuntimeError) as exc:
                self._conectada = False
                self._ultimo_erro = str(exc)
                if isinstance(exc, ClientError):
                    codigo = exc.response.get("Error", {}).get("Code", "")
                    if codigo in ("AWS.SimpleQueueService.NonExistentQueue", "QueueDoesNotExist"):
                        self._queue_url = None
                logger.warning(
                    "Erro ao consumir fila de auditoria %s (retry em %.1fs): %s",
                    self._queue_name,
                    backoff,
                    exc,
                )
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2.0, self._backoff_max)
            except Exception as exc:  # noqa: BLE001
                self._conectada = False
                self._ultimo_erro = str(exc)
                logger.exception(
                    "Erro inesperado no loop da fila de auditoria %s (retry em %.1fs)",
                    self._queue_name,
                    backoff,
                )
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2.0, self._backoff_max)


_auditoria_worker: AuditoriaWorker | None = None


def get_auditoria_worker() -> AuditoriaWorker:
    global _auditoria_worker
    if _auditoria_worker is None:
        _auditoria_worker = AuditoriaWorker()
    return _auditoria_worker
