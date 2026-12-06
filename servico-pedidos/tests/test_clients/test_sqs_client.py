"""Testes do SQSClient (AWS real IAM Role, AWS Academy Session Token e LocalStack)."""

from __future__ import annotations

import uuid
from typing import Any
from unittest.mock import MagicMock

from botocore.exceptions import ClientError

from app.clients.sqs_client import SQSClient


def test_sqs_client_aws_real_usa_iam_role_ou_session_token(monkeypatch) -> None:
    """Endpoint vazio não injeta chaves 'test' e suporta AWS_SESSION_TOKEN (AWS Academy)."""
    chamadas: list[dict[str, Any]] = []

    def _fake_client(service: str, **kwargs: Any) -> MagicMock:
        assert service == "sqs"
        chamadas.append(kwargs)
        return MagicMock()

    monkeypatch.setattr("app.clients.sqs_client.boto3.client", _fake_client)

    # 1. AWS real + credenciais 'test' ou vazias -> delega para IAM Role
    SQSClient(
        region_name="us-east-1",
        endpoint_url="",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    assert "endpoint_url" not in chamadas[0]
    assert "aws_access_key_id" not in chamadas[0]
    assert "aws_secret_access_key" not in chamadas[0]
    assert "aws_session_token" not in chamadas[0]

    # 2. AWS Academy Sandbox com credenciais temporárias
    SQSClient(
        region_name="us-east-1",
        endpoint_url="",
        aws_access_key_id="ASIAPEDIDOS123",
        aws_secret_access_key="SECRETPEDIDOS",
        aws_session_token="SESSIONTOKENPEDIDOS",
    )
    assert "endpoint_url" not in chamadas[1]
    assert chamadas[1]["aws_access_key_id"] == "ASIAPEDIDOS123"
    assert chamadas[1]["aws_secret_access_key"] == "SECRETPEDIDOS"
    assert chamadas[1]["aws_session_token"] == "SESSIONTOKENPEDIDOS"

    # 3. LocalStack (dev): usa endpoint_url e fallback 'test'
    SQSClient(
        region_name="us-east-1",
        endpoint_url="http://localstack:4566",
        aws_access_key_id="",
        aws_secret_access_key="",
    )
    assert chamadas[2]["endpoint_url"] == "http://localstack:4566"
    assert chamadas[2]["aws_access_key_id"] == "test"
    assert chamadas[2]["aws_secret_access_key"] == "test"


def test_sqs_client_invalida_cache_url_em_falha_best_effort(monkeypatch) -> None:
    fake_boto = MagicMock()
    fake_boto.get_queue_url.return_value = {
        "QueueUrl": "https://sqs.us-east-1.amazonaws.com/123456789012/caixanamao-pedidos-criados"
    }
    fake_boto.send_message.side_effect = ClientError(
        {"Error": {"Code": "AWS.SimpleQueueService.NonExistentQueue", "Message": "missing"}},
        "SendMessage",
    )
    monkeypatch.setattr("app.clients.sqs_client.boto3.client", lambda *a, **kw: fake_boto)

    client = SQSClient(endpoint_url="")
    ok = client.publish_pedido_criado(
        pedido_id=uuid.uuid4(),
        vendedor_id=uuid.uuid4(),
        total="15.00",
        itens=[{"item_id": str(uuid.uuid4()), "quantidade": 1}],
    )

    assert ok is False
    assert client._queue_url is None
