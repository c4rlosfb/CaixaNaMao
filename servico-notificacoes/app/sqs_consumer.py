"""Consumidor assíncrono AWS SQS / LocalStack com long polling, DLQ e backoff.

Decisões de engenharia (ADR-005 / Issue #19):
- Long Polling (`WaitTimeSeconds=10`) com `read_timeout > WaitTimeSeconds` para
  reduzir chamadas vazias (custo AWS Free Tier) sem falsos timeouts do botocore;
- ACK explícito (`delete_message`) apenas após `PROCESSADO` ou `DUPLICADO`;
  mensagens `POISON_PILL` e `ERRO_TRANSITORIO` permanecem na fila para que o SQS
  faça retry após `VisibilityTimeout` e encaminhe à DLQ após `maxReceiveCount`;
- Chamadas bloqueantes do `boto3` isoladas em `asyncio.to_thread` para manter o
  event loop do FastAPI responsivo;
- Backoff exponencial com teto e shutdown gracioso instantâneo via `asyncio.Event`.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Protocol, runtime_checkable

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.processor import EventProcessor, ResultadoProcessamento

logger = logging.getLogger(__name__)

# Retenção de 4 dias conforme ADR-005 e limite de 3 tentativas antes da DLQ.
RETENCAO_PADRAO_SQS = "345600"
MAX_RECEIVE_COUNT_DLQ = 3


@runtime_checkable
class SQSAdapter(Protocol):
    """Interface enxuta do cliente SQS para facilitar testes sem broker real."""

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


class Boto3SQSAdapter:
    """Implementação concreta usando `boto3` (AWS SQS real ou LocalStack)."""

    def __init__(
        self,
        *,
        region_name: str,
        endpoint_url: str | None = None,
        aws_access_key_id: str | None = None,
        aws_secret_access_key: str | None = None,
        aws_session_token: str | None = None,
        wait_time_seconds: int = 10,
        auto_create_queues: bool = True,
    ) -> None:
        endpoint_limpo = endpoint_url.strip() if endpoint_url else None
        self._endpoint_url = endpoint_limpo or None
        self._auto_create_queues = auto_create_queues

        kwargs: dict[str, Any] = {
            "region_name": region_name,
            "config": Config(
                connect_timeout=3.0,
                # read_timeout DEVE exceder WaitTimeSeconds do long polling.
                read_timeout=max(5.0, float(wait_time_seconds) + 5.0),
                retries={"max_attempts": 2, "mode": "standard"},
            ),
        }
        if self._endpoint_url:
            kwargs["endpoint_url"] = self._endpoint_url
            kwargs["aws_access_key_id"] = aws_access_key_id or "test"
            kwargs["aws_secret_access_key"] = aws_secret_access_key or "test"
        elif (
            aws_access_key_id
            and aws_secret_access_key
            and aws_access_key_id != "test"
            and aws_secret_access_key != "test"
        ):
            # Em AWS real: aceita credenciais explícitas (incl. AWS Academy AWS_SESSION_TOKEN);
            # quando ausentes, delega automaticamente à IAM Role da instância EC2.
            kwargs["aws_access_key_id"] = aws_access_key_id
            kwargs["aws_secret_access_key"] = aws_secret_access_key
            if aws_session_token:
                kwargs["aws_session_token"] = aws_session_token

        self._client = boto3.client("sqs", **kwargs)

    def obter_ou_garantir_url(self, queue_name: str) -> str:
        try:
            resp = self._client.get_queue_url(QueueName=queue_name)
            return str(resp["QueueUrl"])
        except ClientError as exc:
            erro_codigo = exc.response.get("Error", {}).get("Code", "")
            deve_criar = (
                erro_codigo in ("AWS.SimpleQueueService.NonExistentQueue", "QueueDoesNotExist")
                and self._auto_create_queues
                and bool(self._endpoint_url)
            )
            if not deve_criar:
                raise

            dlq_name = f"{queue_name}-dlq"
            dlq_resp = self._client.create_queue(
                QueueName=dlq_name,
                Attributes={"MessageRetentionPeriod": RETENCAO_PADRAO_SQS},
            )
            dlq_url = str(dlq_resp["QueueUrl"])
            dlq_attrs = self._client.get_queue_attributes(
                QueueUrl=dlq_url,
                AttributeNames=["QueueArn"],
            )
            dlq_arn = dlq_attrs["Attributes"]["QueueArn"]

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
            logger.info(
                "Fila SQS criada automaticamente no endpoint local: %s (DLQ=%s)",
                queue_name,
                dlq_name,
            )
            return str(created["QueueUrl"])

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


@dataclass
class EstadoFilaConsumer:
    nome: str
    conectada: bool = False
    url: str | None = None
    ultimo_poll_em: str | None = None
    ultimo_erro: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "nome": self.nome,
            "conectada": self.conectada,
            "ultimo_poll_em": self.ultimo_poll_em,
            "ultimo_erro": self.ultimo_erro,
        }


class SQSConsumerWorker:
    """Orquestra loops concorrentes de consumo (1 task por fila) com shutdown gracioso."""

    def __init__(
        self,
        *,
        adapter: SQSAdapter,
        processor: EventProcessor,
        queues: Sequence[str],
        max_messages: int = 10,
        wait_time_seconds: int = 10,
        visibility_timeout: int = 30,
        backoff_inicial_segundos: float = 1.0,
        backoff_max_segundos: float = 30.0,
    ) -> None:
        self._adapter = adapter
        self._processor = processor
        self._queues = list(queues)
        self._max_messages = max_messages
        self._wait_time_seconds = wait_time_seconds
        self._visibility_timeout = visibility_timeout
        self._backoff_inicial = backoff_inicial_segundos
        self._backoff_max = backoff_max_segundos

        self._stop_event = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []
        self._estados: dict[str, EstadoFilaConsumer] = {
            q: EstadoFilaConsumer(nome=q) for q in self._queues
        }

    @property
    def ativo(self) -> bool:
        return bool(self._tasks) and any(not t.done() for t in self._tasks)

    def status_filas(self) -> dict[str, dict[str, Any]]:
        return {nome: estado.to_dict() for nome, estado in self._estados.items()}

    async def iniciar(self) -> None:
        if self._tasks:
            return
        self._stop_event.clear()
        for queue_name in self._queues:
            task = asyncio.create_task(
                self._loop_fila(queue_name),
                name=f"sqs-consumer-{queue_name}",
            )
            self._tasks.append(task)
        logger.info("SQSConsumerWorker iniciado para filas: %s", ", ".join(self._queues))

    async def parar(self) -> None:
        self._stop_event.set()
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        logger.info("SQSConsumerWorker encerrado graciosamente.")

    async def consumir_ciclo(self, queue_name: str) -> int:
        """Executa um único ciclo de polling + processamento para uma fila.

        Método público pensado também para testes determinísticos sem loop infinito.
        Retorna a quantidade de mensagens recebidas no ciclo.
        """
        estado = self._estados.setdefault(queue_name, EstadoFilaConsumer(nome=queue_name))
        if estado.url is None:
            estado.url = await asyncio.to_thread(
                self._adapter.obter_ou_garantir_url, queue_name
            )

        mensagens = await asyncio.to_thread(
            self._adapter.receber_mensagens,
            estado.url,
            max_messages=self._max_messages,
            wait_time_seconds=self._wait_time_seconds,
            visibility_timeout=self._visibility_timeout,
        )
        estado.conectada = True
        estado.ultimo_erro = None
        estado.ultimo_poll_em = datetime.now(timezone.utc).isoformat()

        for msg in mensagens:
            resultado = await self._processor.processar_mensagem(
                fila=queue_name,
                mensagem_sqs=msg,
            )
            if resultado in (
                ResultadoProcessamento.PROCESSADO,
                ResultadoProcessamento.DUPLICADO,
            ):
                receipt = msg.get("ReceiptHandle")
                if receipt:
                    try:
                        await asyncio.to_thread(
                            self._adapter.deletar_mensagem,
                            estado.url,
                            str(receipt),
                        )
                    except (BotoCoreError, ClientError, OSError) as exc:
                        logger.warning(
                            "Falha ao deletar mensagem da fila %s (será deduplicada no retry): %s",
                            queue_name,
                            exc,
                        )
        return len(mensagens)

    async def _loop_fila(self, queue_name: str) -> None:
        estado = self._estados[queue_name]
        backoff = self._backoff_inicial

        while not self._stop_event.is_set():
            try:
                await self.consumir_ciclo(queue_name)
                backoff = self._backoff_inicial
            except asyncio.CancelledError:
                raise
            except (BotoCoreError, ClientError, OSError, RuntimeError) as exc:
                estado.conectada = False
                estado.ultimo_erro = str(exc)
                # Invalida URL em cache se a fila desapareceu ou o endpoint reiniciou.
                if isinstance(exc, ClientError):
                    codigo = exc.response.get("Error", {}).get("Code", "")
                    if codigo in ("AWS.SimpleQueueService.NonExistentQueue", "QueueDoesNotExist"):
                        estado.url = None
                logger.warning(
                    "Erro ao consumir fila SQS %s (retry em %.1fs): %s",
                    queue_name,
                    backoff,
                    exc,
                )
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2.0, self._backoff_max)
            except Exception as exc:  # noqa: BLE001 - worker resiliente não morre por erro pontual
                estado.conectada = False
                estado.ultimo_erro = str(exc)
                logger.exception(
                    "Erro inesperado no loop da fila %s (retry em %.1fs)", queue_name, backoff
                )
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2.0, self._backoff_max)
