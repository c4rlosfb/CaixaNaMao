"""Publisher SQS para eventos de pedido.

Decisão: fire-and-forget (ADR-005 + docs/arquitetura.md §4.3).
Falha de publicação é logada mas NÃO bloqueia o retorno 201.

Fila: `caixanamao-pedidos-criados` — **Standard** (at-least-once, sem ordenação).
Por isso:

* nenhum `MessageGroupId`/`MessageDeduplicationId` é enviado: esses parâmetros
  são exclusivos de filas FIFO e o SQS devolve `InvalidParameterValue` quando
  vêm para uma fila Standard (o evento nunca era publicado);
* o consumidor DEVE ser idempotente via `event_id`.
"""

from __future__ import annotations

import json
import logging
import uuid
from datetime import datetime, timezone

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.config import settings
from app.telemetry import get_correlation_id, get_request_id

logger = logging.getLogger(__name__)


class SQSClient:
    """Wrapper sobre boto3 para publicar eventos na fila SQS."""

    def __init__(
        self,
        *,
        region_name: str | None = None,
        endpoint_url: str | None = None,
        aws_access_key_id: str | None = None,
        aws_secret_access_key: str | None = None,
        aws_session_token: str | None = None,
        queue_name: str | None = None,
    ) -> None:
        regiao = region_name if region_name is not None else settings.aws_default_region
        raw_endpoint = endpoint_url if endpoint_url is not None else settings.aws_endpoint_url
        endpoint_limpo = raw_endpoint.strip() if raw_endpoint else None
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
        self._queue_name = queue_name or settings.sqs_queue_pedidos

        kwargs: dict = {
            "region_name": regiao,
            # Best-effort não pode virar espera longa: falha rápido e não fica
            # retentando com conexão pendurada (a publicação nunca bloqueia o 201).
            "config": Config(
                connect_timeout=2.0,
                read_timeout=2.0,
                retries={"max_attempts": 1, "mode": "standard"},
            ),
        }
        if endpoint_limpo:
            kwargs["endpoint_url"] = endpoint_limpo
            kwargs["aws_access_key_id"] = access_key or "test"
            kwargs["aws_secret_access_key"] = secret_key or "test"
        elif (
            access_key
            and secret_key
            and access_key != "test"
            and secret_key != "test"
        ):
            # Em AWS real: aceita credenciais explícitas (incl. AWS Academy AWS_SESSION_TOKEN);
            # quando ausentes, delega automaticamente à IAM Role da instância EC2.
            kwargs["aws_access_key_id"] = access_key
            kwargs["aws_secret_access_key"] = secret_key
            if session_token:
                kwargs["aws_session_token"] = session_token

        self._sqs = boto3.client("sqs", **kwargs)
        self._queue_url: str | None = None

    def _get_queue_url(self) -> str:
        """URL da fila, resolvida uma única vez por processo."""
        if self._queue_url is None:
            response = self._sqs.get_queue_url(QueueName=self._queue_name)
            self._queue_url = response["QueueUrl"]
        return self._queue_url

    def publish_pedido_criado(
        self,
        pedido_id: uuid.UUID,
        vendedor_id: uuid.UUID,
        total: str,
        itens: list[dict],
        correlation_id: str | None = None,
        request_id: str | None = None,
    ) -> bool:
        """Publica o evento PedidoCriado com metadados de rastreio distribuído.

        Best-effort: falha é logada e devolvida como `False` — nunca propaga para
        o cliente (a política está em ADR-005 e na matriz de riscos). Chamar
        **após** o commit do pedido.
        """
        corr_id = correlation_id or get_correlation_id() or str(uuid.uuid4())
        req_id = request_id or get_request_id() or str(uuid.uuid4())
        event = {
            "event_id": str(uuid.uuid4()),  # idempotência no consumidor
            "event_type": "PedidoCriado",
            "correlation_id": corr_id,
            "request_id": req_id,
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "payload": {
                "pedido_id": str(pedido_id),
                "vendedor_id": str(vendedor_id),
                "total": str(total),
                "itens": itens,
            },
        }
        try:
            self._sqs.send_message(
                QueueUrl=self._get_queue_url(),
                MessageBody=json.dumps(event),
                MessageAttributes={
                    "correlation_id": {
                        "DataType": "String",
                        "StringValue": corr_id,
                    },
                    "request_id": {
                        "DataType": "String",
                        "StringValue": req_id,
                    },
                },
            )
            logger.info("Evento PedidoCriado publicado: pedido_id=%s [corr=%s]", pedido_id, corr_id)
            return True
        except (BotoCoreError, ClientError) as exc:
            self._queue_url = None
            logger.error(
                "Falha ao publicar PedidoCriado no SQS (pedido_id=%s, fila=%s): %s",
                pedido_id,
                self._queue_name,
                exc,
            )
            return False


# Instância singleton
_sqs_client: SQSClient | None = None


def get_sqs_client() -> SQSClient:
    global _sqs_client
    if _sqs_client is None:
        _sqs_client = SQSClient()
    return _sqs_client
