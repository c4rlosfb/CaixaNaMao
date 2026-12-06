"""Testes do SQSConsumerWorker e Boto3SQSAdapter (ACK, DLQ, backoff e shutdown)."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError

from app.channels import HistoricoNotificacoes
from app.idempotency import InMemoryIdempotencyStore
from app.processor import EventProcessor
from app.sqs_consumer import Boto3SQSAdapter, SQSConsumerWorker
from tests.conftest import montar_msg_estoque_atualizado, montar_msg_pedido_criado


class FakeSQSAdapter:
    """Broker SQS em memória para testar ACK/NACK, DLQ e loops concorrentes."""

    def __init__(self, filas_iniciais: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.filas: dict[str, list[dict[str, Any]]] = {
            k: list(v) for k, v in (filas_iniciais or {}).items()
        }
        self.deletadas: list[tuple[str, str]] = []
        self.erros_receber: list[Exception] = []
        self.chamadas_url: list[str] = []

    def obter_ou_garantir_url(self, queue_name: str) -> str:
        self.chamadas_url.append(queue_name)
        return f"http://localstack:4566/000000000000/{queue_name}"

    def receber_mensagens(
        self,
        queue_url: str,
        *,
        max_messages: int,
        wait_time_seconds: int,
        visibility_timeout: int,
    ) -> list[dict[str, Any]]:
        if self.erros_receber:
            raise self.erros_receber.pop(0)
        nome = queue_url.rsplit("/", 1)[-1]
        pendentes = self.filas.get(nome, [])
        lote = pendentes[:max_messages]
        self.filas[nome] = pendentes[max_messages:]
        return lote

    def deletar_mensagem(self, queue_url: str, receipt_handle: str) -> None:
        self.deletadas.append((queue_url, receipt_handle))


async def test_consumir_ciclo_faz_ack_apenas_para_processado_e_duplicado(
    processor: EventProcessor,
) -> None:
    ev_dup = str(uuid.uuid4())
    msg_ok = montar_msg_pedido_criado(event_id=ev_dup, receipt_handle="rh-ok")
    msg_dup = montar_msg_pedido_criado(event_id=ev_dup, receipt_handle="rh-dup")
    msg_poison = {"MessageId": "m-bad", "ReceiptHandle": "rh-poison", "Body": "{invalido"}

    adapter = FakeSQSAdapter(
        {"caixanamao-pedidos-criados": [msg_ok, msg_dup, msg_poison]}
    )
    worker = SQSConsumerWorker(
        adapter=adapter,
        processor=processor,
        queues=["caixanamao-pedidos-criados"],
        wait_time_seconds=0,
    )

    recebidas = await worker.consumir_ciclo("caixanamao-pedidos-criados")

    assert recebidas == 3
    receipts_deletados = [rh for _, rh in adapter.deletadas]
    assert receipts_deletados == ["rh-ok", "rh-dup"]
    assert "rh-poison" not in receipts_deletados  # mantida para DLQ


async def test_consumir_ciclo_nao_faz_ack_em_falha_transitoria() -> None:
    class CanalQueFalha:
        async def enviar(self, notificacao) -> None:
            raise RuntimeError("erro temporário de rede")

    proc = EventProcessor(
        idempotency=InMemoryIdempotencyStore(),
        channels=[CanalQueFalha()],
    )
    adapter = FakeSQSAdapter(
        {"caixanamao-pedidos-criados": [montar_msg_pedido_criado(receipt_handle="rh-fail")]}
    )
    worker = SQSConsumerWorker(
        adapter=adapter,
        processor=proc,
        queues=["caixanamao-pedidos-criados"],
        wait_time_seconds=0,
    )

    await worker.consumir_ciclo("caixanamao-pedidos-criados")
    assert adapter.deletadas == []


async def test_worker_consome_duas_filas_concorrentemente_e_encerra_graciosamente(
    processor: EventProcessor,
    historico: HistoricoNotificacoes,
) -> None:
    adapter = FakeSQSAdapter(
        {
            "caixanamao-pedidos-criados": [montar_msg_pedido_criado(receipt_handle="rh-p1")],
            "caixanamao-estoque-atualizado": [
                montar_msg_estoque_atualizado(quantidade_disponivel=0, receipt_handle="rh-e1")
            ],
        }
    )
    worker = SQSConsumerWorker(
        adapter=adapter,
        processor=processor,
        queues=["caixanamao-pedidos-criados", "caixanamao-estoque-atualizado"],
        wait_time_seconds=0,
        backoff_inicial_segundos=0.02,
    )

    await worker.iniciar()
    assert worker.ativo is True
    for _ in range(50):
        if historico.total() >= 2:
            break
        await asyncio.sleep(0.02)
    await worker.parar()

    assert worker.ativo is False
    assert historico.total() == 2
    assert len(adapter.deletadas) == 2


async def test_worker_invalida_url_e_recupera_apos_queue_does_not_exist(
    processor: EventProcessor,
    historico: HistoricoNotificacoes,
) -> None:
    erro_fila = ClientError(
        {"Error": {"Code": "AWS.SimpleQueueService.NonExistentQueue", "Message": "gone"}},
        "ReceiveMessage",
    )
    adapter = FakeSQSAdapter(
        {"caixanamao-pedidos-criados": [montar_msg_pedido_criado(receipt_handle="rh-rec")]}
    )
    adapter.erros_receber.append(erro_fila)

    worker = SQSConsumerWorker(
        adapter=adapter,
        processor=processor,
        queues=["caixanamao-pedidos-criados"],
        wait_time_seconds=0,
        backoff_inicial_segundos=0.01,
        backoff_max_segundos=0.05,
    )

    await worker.iniciar()
    for _ in range(50):
        if historico.total() >= 1:
            break
        await asyncio.sleep(0.02)
    await worker.parar()

    assert historico.total() == 1
    # URL foi resolvida 2 vezes (inicial + re-resolução após NonExistentQueue)
    assert len(adapter.chamadas_url) >= 2


def test_boto3_adapter_cria_fila_e_dlq_automaticamente_no_localstack(monkeypatch) -> None:
    fake_boto = MagicMock()
    fake_boto.get_queue_url.side_effect = ClientError(
        {"Error": {"Code": "AWS.SimpleQueueService.NonExistentQueue", "Message": "missing"}},
        "GetQueueUrl",
    )
    fake_boto.create_queue.side_effect = [
        {"QueueUrl": "http://localstack:4566/000000000000/fila-x-dlq"},
        {"QueueUrl": "http://localstack:4566/000000000000/fila-x"},
    ]
    fake_boto.get_queue_attributes.return_value = {
        "Attributes": {"QueueArn": "arn:aws:sqs:us-east-1:000000000000:fila-x-dlq"}
    }
    monkeypatch.setattr("app.sqs_consumer.boto3.client", lambda *args, **kwargs: fake_boto)

    adapter = Boto3SQSAdapter(
        region_name="us-east-1",
        endpoint_url="http://localstack:4566",
        auto_create_queues=True,
    )
    url = adapter.obter_ou_garantir_url("fila-x")

    assert url == "http://localstack:4566/000000000000/fila-x"
    assert fake_boto.create_queue.call_count == 2
    attrs_principal = fake_boto.create_queue.call_args_list[1].kwargs["Attributes"]
    redrive = json.loads(attrs_principal["RedrivePolicy"])
    assert redrive["deadLetterTargetArn"] == "arn:aws:sqs:us-east-1:000000000000:fila-x-dlq"
    assert redrive["maxReceiveCount"] == "3"
    assert attrs_principal["MessageRetentionPeriod"] == "345600"


def test_boto3_adapter_nao_cria_fila_automaticamente_em_aws_real(monkeypatch) -> None:
    fake_boto = MagicMock()
    fake_boto.get_queue_url.side_effect = ClientError(
        {"Error": {"Code": "AWS.SimpleQueueService.NonExistentQueue", "Message": "missing"}},
        "GetQueueUrl",
    )
    monkeypatch.setattr("app.sqs_consumer.boto3.client", lambda *args, **kwargs: fake_boto)

    adapter = Boto3SQSAdapter(
        region_name="us-east-1",
        endpoint_url=None,
        auto_create_queues=True,
    )
    with pytest.raises(ClientError):
        adapter.obter_ou_garantir_url("fila-real")
    fake_boto.create_queue.assert_not_called()


def test_boto3_adapter_aws_real_usa_iam_role_ou_session_token(monkeypatch) -> None:
    """Regressão do review do PR #71: endpoint vazio não injeta 'test' e suporta AWS_SESSION_TOKEN."""
    chamadas: list[dict[str, Any]] = []

    def _fake_client(service, **kwargs):
        chamadas.append(kwargs)
        return MagicMock()

    monkeypatch.setattr("app.sqs_consumer.boto3.client", _fake_client)

    # 1. Endpoint vazio + credenciais 'test' -> delega para IAM Role (sem chaves dummy)
    Boto3SQSAdapter(
        region_name="us-east-1",
        endpoint_url="",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    assert "endpoint_url" not in chamadas[0]
    assert "aws_access_key_id" not in chamadas[0]
    assert "aws_secret_access_key" not in chamadas[0]
    assert "aws_session_token" not in chamadas[0]

    # 2. AWS Academy Sandbox (credenciais temporárias com AWS_SESSION_TOKEN)
    Boto3SQSAdapter(
        region_name="us-east-1",
        endpoint_url="",
        aws_access_key_id="ASIAEXAMPLE",
        aws_secret_access_key="SECRETEXAMPLE",
        aws_session_token="SESSIONTOKENEXAMPLE",
    )
    assert "endpoint_url" not in chamadas[1]
    assert chamadas[1]["aws_access_key_id"] == "ASIAEXAMPLE"
    assert chamadas[1]["aws_secret_access_key"] == "SECRETEXAMPLE"
    assert chamadas[1]["aws_session_token"] == "SESSIONTOKENEXAMPLE"
