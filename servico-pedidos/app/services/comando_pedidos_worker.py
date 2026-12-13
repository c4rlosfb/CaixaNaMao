"""Worker consumidor SQS (*Competing Consumers*) para `caixanamao-comandos-pedidos` (Issue #95).

Arquitetura Queue-Based Load Leveling:
- Múltiplas réplicas de `servico-pedidos` disputam mensagens da fila Standard
  `caixanamao-comandos-pedidos` com long polling (`WaitTimeSeconds=10`);
- Cada comando `CriarPedido` é processado via `PedidoService.criar_pedido_com_status(...)`,
  que é idempotente por `pedido_id` (chave primária em `pedidos_db` + deduplicação e
  lock distribuído Redis no `servico-estoque`);
- O ACK (`delete_message`) ocorre **somente após** o commit no banco (ou em rejeição
  terminal de negócio, como `ESTOQUE_INSUFICIENTE`, após notificar SSE);
- Falhas transitórias (`503`, `ESTOQUE_BLOQUEADO`, banco/rede) e poison pills **não**
  recebem ACK, permitindo retry automático em outra réplica e envio à DLQ
  `caixanamao-comandos-pedidos-dlq` após `maxReceiveCount=3`.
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
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.jwt import TokenPayload
from app.clients.audit_client import AuditClient, get_audit_client
from app.clients.estoque_client import EstoqueClient, get_estoque_client
from app.clients.sqs_client import SQSClient, get_sqs_client
from app.config import settings
from app.db import AsyncSessionFactory
from app.schemas.pedido import PedidoCreate
from app.services.pedido_eventos import PedidoEventBus, get_pedido_event_bus
from app.services.pedido_service import PedidoService
from app.telemetry import actor_scope, correlation_scope, validar_uuid

logger = logging.getLogger(__name__)

RETENCAO_PADRAO_SQS = "345600"
MAX_RECEIVE_COUNT_DLQ = 3


class ResultadoComando(str, Enum):
    CONFIRMADO = "CONFIRMADO"
    DUPLICADO = "DUPLICADO"
    REJEITADO_NEGOCIO = "REJEITADO_NEGOCIO"
    ERRO_TRANSITORIO = "ERRO_TRANSITORIO"
    ERRO_PERSISTENTE = "ERRO_PERSISTENTE"


@runtime_checkable
class ComandosSQSAdapter(Protocol):
    """Interface de leitura/ACK da fila de comandos para produção e testes determinísticos."""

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


class Boto3ComandosSQSAdapter:
    """Adaptador `boto3` para consumo de `caixanamao-comandos-pedidos`."""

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
            aws_access_key_id if aws_access_key_id is not None else settings.aws_access_key_id
        )
        secret_key = (
            aws_secret_access_key
            if aws_secret_access_key is not None
            else settings.aws_secret_access_key
        )
        session_token = (
            aws_session_token if aws_session_token is not None else settings.aws_session_token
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
    """True quando há LocalStack, credenciais AWS explícitas ou runtime em container (IAM Role)."""
    return bool(
        (settings.aws_endpoint_url and settings.aws_endpoint_url.strip())
        or (settings.aws_access_key_id and settings.aws_access_key_id.strip())
        or os.path.exists("/.dockerenv")
    )


class ComandoPedidosWorker:
    """Consumidor SQS em background para `caixanamao-comandos-pedidos`."""

    def __init__(
        self,
        *,
        adapter: ComandosSQSAdapter | None = None,
        queue_name: str | None = None,
        session_factory: Callable[[], AbstractAsyncContextManager[AsyncSession]] | None = None,
        estoque_getter: Callable[[], EstoqueClient] = get_estoque_client,
        sqs_getter: Callable[[], SQSClient] = get_sqs_client,
        audit_getter: Callable[[], AuditClient] = get_audit_client,
        event_bus: PedidoEventBus | None = None,
        max_messages: int | None = None,
        wait_time_seconds: int | None = None,
        visibility_timeout: int | None = None,
        backoff_inicial_segundos: float = 1.0,
        backoff_max_segundos: float = 30.0,
    ) -> None:
        self._queue_name = queue_name or settings.sqs_queue_comandos_pedidos
        self._wait_time = (
            wait_time_seconds
            if wait_time_seconds is not None
            else settings.sqs_comandos_wait_time_seconds
        )
        self._max_messages = (
            max_messages if max_messages is not None else settings.sqs_comandos_max_messages
        )
        self._visibility_timeout = (
            visibility_timeout
            if visibility_timeout is not None
            else settings.sqs_comandos_visibility_timeout
        )
        self._adapter = adapter or Boto3ComandosSQSAdapter(
            wait_time_seconds=self._wait_time,
            auto_create_queues=settings.sqs_auto_create_queues,
        )
        self._session_factory = session_factory or AsyncSessionFactory
        self._estoque_getter = estoque_getter
        self._sqs_getter = sqs_getter
        self._audit_getter = audit_getter
        self._event_bus = event_bus or get_pedido_event_bus()
        self._backoff_inicial = backoff_inicial_segundos
        self._backoff_max = backoff_max_segundos

        self._stop_event = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._queue_url: str | None = None
        self._conectada = False
        self._ultimo_poll_em: str | None = None
        self._ultimo_erro: str | None = None
        self._contadores = {
            "confirmados": 0,
            "duplicados": 0,
            "rejeitados": 0,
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
            name=f"sqs-comandos-{self._queue_name}",
        )
        logger.info("ComandoPedidosWorker iniciado para a fila %s", self._queue_name)

    async def parar(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        logger.info("ComandoPedidosWorker encerrado graciosamente.")

    @staticmethod
    def _reconstruir_ator(
        comando: dict[str, Any],
        vendedor_id: uuid.UUID,
        barraca_id: uuid.UUID,
    ) -> TokenPayload:
        ator_raw = comando.get("actor")
        if isinstance(ator_raw, dict):
            return TokenPayload(
                sub=str(ator_raw.get("sub") or vendedor_id),
                role=str(ator_raw.get("role") or "BARRACA"),
                barraca_id=str(ator_raw.get("barraca_id") or barraca_id),
                email=ator_raw.get("email"),
                nome=ator_raw.get("nome"),
                oauth_provider=ator_raw.get("oauth_provider"),
                auth_method=ator_raw.get("auth_method"),
            )
        return TokenPayload(
            sub=str(vendedor_id),
            role="BARRACA",
            barraca_id=str(barraca_id),
        )

    async def processar_mensagem(self, mensagem_sqs: dict[str, Any]) -> ResultadoComando:
        """Processa uma mensagem de comando `CriarPedido`.

        Retorna `CONFIRMADO`, `DUPLICADO` ou `REJEITADO_NEGOCIO` quando a mensagem pode
        receber ACK; retorna `ERRO_TRANSITORIO` ou `ERRO_PERSISTENTE` quando deve
        permanecer não confirmada para retry / DLQ.
        """
        try:
            corpo = json.loads(str(mensagem_sqs.get("Body") or ""))
            if not isinstance(corpo, dict):
                raise ValueError("Corpo da mensagem SQS deve ser um objeto JSON")
            pedido_id = uuid.UUID(str(corpo["pedido_id"]))
            vendedor_id = uuid.UUID(str(corpo["vendedor_id"]))
            barraca_id = uuid.UUID(str(corpo["barraca_id"]))
            payload = PedidoCreate.model_validate({"itens": corpo["itens"]})
        except (KeyError, ValueError, TypeError, ValidationError, json.JSONDecodeError) as exc:
            self._contadores["falhas"] += 1
            logger.error("Mensagem inválida em %s (seguirá para retry/DLQ): %s", self._queue_name, exc)
            return ResultadoComando.ERRO_PERSISTENTE

        attrs = mensagem_sqs.get("MessageAttributes") or {}
        corr_attr = (attrs.get("correlation_id") or {}).get("StringValue")
        req_attr = (attrs.get("request_id") or {}).get("StringValue")
        corr_id = str(corpo.get("correlation_id") or corr_attr or uuid.uuid4())
        req_id = str(corpo.get("request_id") or req_attr or uuid.uuid4())
        idempotency_key = corpo.get("idempotency_key")
        raw_terminal = validar_uuid(corpo.get("terminal_id"))
        terminal_id = uuid.UUID(raw_terminal) if raw_terminal else None
        ip_origem = corpo.get("ip_origem")
        ator = self._reconstruir_ator(corpo, vendedor_id, barraca_id)

        with (
            correlation_scope(correlation_id=corr_id, request_id=req_id),
            actor_scope(
                actor_id=str(ator.vendedor_id),
                actor_email=ator.actor_email,
                oauth_provider=ator.oauth_provider,
            ),
        ):
            try:
                async with self._session_factory() as session:
                    service = PedidoService(
                        db=session,
                        estoque=self._estoque_getter(),
                        sqs=self._sqs_getter(),
                    )
                    pedido, criado_novo = await service.criar_pedido_com_status(
                        vendedor_id=vendedor_id,
                        payload=payload,
                        idempotency_key=idempotency_key,
                        barraca_id=barraca_id,
                        pedido_id_fornecido=pedido_id,
                        terminal_id=terminal_id,
                    )

                if criado_novo:
                    self._audit_getter().agendar_evento(
                        actor=ator,
                        acao="PEDIDO_CRIADO",
                        recurso_tipo="pedido",
                        recurso_id=str(pedido.id),
                        barraca_id=pedido.barraca_id,
                        terminal_id=terminal_id,
                        ip_origem=str(ip_origem) if ip_origem else None,
                        correlation_id=corr_id,
                        request_id=req_id,
                        detalhes={
                            "modo": "async_sqs",
                            "total": str(pedido.total),
                            "quantidade_itens": len(pedido.itens),
                            "itens": [
                                {"item_id": str(i.item_id), "quantidade": i.quantidade}
                                for i in pedido.itens
                            ],
                        },
                    )
                    self._contadores["confirmados"] += 1
                else:
                    self._contadores["duplicados"] += 1

                status_str = (
                    pedido.status.value if hasattr(pedido.status, "value") else str(pedido.status)
                )
                await self._event_bus.publicar_resultado(
                    pedido.id,
                    status=status_str,
                    barraca_id=pedido.barraca_id,
                    vendedor_id=pedido.vendedor_id,
                    correlation_id=corr_id,
                    total=str(pedido.total),
                )
                return (
                    ResultadoComando.CONFIRMADO
                    if criado_novo
                    else ResultadoComando.DUPLICADO
                )
            except HTTPException as exc:
                detalhe = str(exc.detail)
                # 503 (estoque/circuito/banco indisponível) ou 409 de lock temporário -> retry SQS / DLQ
                transitorio = exc.status_code == 503 or (
                    exc.status_code == 409 and "em uso" in detalhe.lower()
                )
                if transitorio:
                    self._contadores["falhas"] += 1
                    logger.warning(
                        "Falha transitória ao processar comando do pedido %s (HTTP %s: %s) — sem ACK para retry",
                        pedido_id,
                        exc.status_code,
                        detalhe,
                    )
                    return ResultadoComando.ERRO_TRANSITORIO

                # Rejeição definitiva de domínio (ex.: ESTOQUE_INSUFICIENTE) -> avisa SSE e faz ACK
                self._contadores["rejeitados"] += 1
                await self._event_bus.publicar_resultado(
                    pedido_id,
                    status="FALHOU",
                    barraca_id=barraca_id,
                    vendedor_id=vendedor_id,
                    correlation_id=corr_id,
                    erro=detalhe,
                    codigo_http=exc.status_code,
                )
                logger.info(
                    "Pedido assíncrono %s rejeitado por regra de domínio (%s: %s)",
                    pedido_id,
                    exc.status_code,
                    detalhe,
                )
                return ResultadoComando.REJEITADO_NEGOCIO
            except Exception as exc:  # noqa: BLE001 - sem ACK: SQS retenta e encaminha à DLQ
                self._contadores["falhas"] += 1
                logger.exception(
                    "Erro inesperado ao consumir comando do pedido %s (seguirá para retry/DLQ): %s",
                    pedido_id,
                    exc,
                )
                return ResultadoComando.ERRO_PERSISTENTE

    async def consumir_ciclo(self) -> int:
        """Executa um ciclo único de polling + processamento + ACK condicional."""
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
            if resultado in (
                ResultadoComando.CONFIRMADO,
                ResultadoComando.DUPLICADO,
                ResultadoComando.REJEITADO_NEGOCIO,
            ):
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
                            "Falha ao fazer ACK da mensagem em %s (idempotência protegerá o retry): %s",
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
                    "Erro ao consumir fila %s (retry em %.1fs): %s",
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
                    "Erro inesperado no loop da fila %s (retry em %.1fs)",
                    self._queue_name,
                    backoff,
                )
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2.0, self._backoff_max)


_comando_worker: ComandoPedidosWorker | None = None


def get_comando_pedidos_worker() -> ComandoPedidosWorker:
    global _comando_worker
    if _comando_worker is None:
        _comando_worker = ComandoPedidosWorker()
    return _comando_worker
