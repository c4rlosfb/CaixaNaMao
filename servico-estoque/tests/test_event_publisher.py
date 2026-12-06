"""Contrato de publicação de eventos: best-effort e FORA do caminho crítico.

Regressão coberta aqui: o handler aguardava o envio ao SQS (`await asyncio.to_thread(...)`).
Com um endpoint de mensageria indisponível, cada reserva passava a levar ~7s e o
cliente gRPC (deadline de 5s) recebia DEADLINE_EXCEEDED — a operação de estoque
acontecia, mas o comando falhava para quem chamou.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import sys
import time
import uuid
from pathlib import Path
from typing import Any

from app.clients.event_publisher import (
    NullEventPublisher,
    SQSEventPublisher,
    novo_evento_estoque_atualizado,
)


def _evento() -> dict[str, object]:
    return {"event_id": "evt-1", "evento": "EstoqueAtualizado"}


async def test_publicacao_nao_bloqueia_o_caminho_critico() -> None:
    """`publicar_estoque_atualizado` agenda e retorna; o envio ocorre em background."""
    publicador = SQSEventPublisher(queue_name="fila-teste")
    enviados: list[dict[str, object]] = []

    def _envio_lento(evento: dict[str, object]) -> None:
        time.sleep(2.0)  # simula broker lento/indisponível
        enviados.append(evento)

    publicador._enviar_e_logar = _envio_lento  # type: ignore[method-assign]

    inicio = time.perf_counter()
    await publicador.publicar_estoque_atualizado(evento=_evento())
    duracao = time.perf_counter() - inicio

    assert duracao < 0.5, f"publicação bloqueou o handler por {duracao:.2f}s"

    await publicador.aguardar_publicacoes()
    assert enviados == [_evento()]


async def test_falha_de_publicacao_nao_propaga_nem_derruba_o_comando() -> None:
    publicador = SQSEventPublisher(queue_name="fila-teste")

    def _falha(evento: dict[str, object]) -> None:
        raise RuntimeError("broker indisponível")

    publicador._enviar_e_logar = _falha  # type: ignore[method-assign]

    # Não levanta — best-effort (ADR-005)
    await publicador.publicar_estoque_atualizado(evento=_evento())
    await publicador.aguardar_publicacoes()


async def test_publicacoes_sao_aguardaveis() -> None:
    publicador = SQSEventPublisher(queue_name="fila-teste")
    ordem: list[int] = []

    def _envio(evento: dict[str, object]) -> None:
        time.sleep(0.05)
        ordem.append(int(str(evento["event_id"]).split("-")[-1]))

    publicador._enviar_e_logar = _envio  # type: ignore[method-assign]

    for i in range(3):
        await publicador.publicar_estoque_atualizado(evento={"event_id": f"evt-{i}"})

    inicio = time.perf_counter()
    await publicador.aguardar_publicacoes()

    assert len(ordem) == 3
    assert time.perf_counter() - inicio < 2.0
    assert publicador._tarefas == set()


async def test_null_publisher_nao_faz_nada() -> None:
    publicador = NullEventPublisher()

    await publicador.publicar_estoque_atualizado(evento=_evento())


async def test_publicacao_em_lote_nao_serializa_espera() -> None:
    """10 publicações agendadas custam ~o tempo de uma (não somam latência)."""
    publicador = SQSEventPublisher(queue_name="fila-teste")

    def _envio_lento(evento: dict[str, object]) -> None:
        time.sleep(1.0)

    publicador._enviar_e_logar = _envio_lento  # type: ignore[method-assign]

    inicio = time.perf_counter()
    for i in range(10):
        await publicador.publicar_estoque_atualizado(evento={"event_id": f"evt-{i}"})
    duracao = time.perf_counter() - inicio

    assert duracao < 0.5, f"10 publicações custaram {duracao:.2f}s no handler"
    await publicador.aguardar_publicacoes()


def test_tarefas_sao_registradas_para_nao_serem_coletadas_pelo_gc() -> None:
    async def cenario() -> None:
        publicador = SQSEventPublisher(queue_name="fila-teste")

        def _envio_lento(evento: dict[str, object]) -> None:
            time.sleep(0.2)

        publicador._enviar_e_logar = _envio_lento  # type: ignore[method-assign]
        await publicador.publicar_estoque_atualizado(evento=_evento())
        assert len(publicador._tarefas) == 1
        await publicador.aguardar_publicacoes()
        assert len(publicador._tarefas) == 0

    asyncio.run(cenario())


def test_sqs_event_publisher_aws_real_iam_role_session_token_e_localstack(monkeypatch) -> None:
    """Valida credenciais boto3 em AWS real (IAM Role / AWS Academy) e LocalStack."""
    chamadas: list[dict[str, object]] = []

    def _fake_client(service: str, **kwargs: object) -> object:
        assert service == "sqs"
        chamadas.append(kwargs)
        return object()

    monkeypatch.setattr("boto3.client", _fake_client)

    # 1. AWS real sem credenciais explícitas (ou 'test') -> delega para IAM Role
    pub_iam = SQSEventPublisher(
        queue_name="caixanamao-estoque-atualizado",
        endpoint_url="",
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    pub_iam._obter_cliente()
    assert "endpoint_url" not in chamadas[0]
    assert "aws_access_key_id" not in chamadas[0]
    assert "aws_secret_access_key" not in chamadas[0]
    assert "aws_session_token" not in chamadas[0]

    # 2. AWS Academy Sandbox com credenciais temporárias + AWS_SESSION_TOKEN
    pub_academy = SQSEventPublisher(
        queue_name="caixanamao-estoque-atualizado",
        endpoint_url="",
        region_name="us-east-1",
        aws_access_key_id="ASIAESTOQUE123",
        aws_secret_access_key="SECRETESTOQUE",
        aws_session_token="SESSIONTOKENESTOQUE",
    )
    pub_academy._obter_cliente()
    assert "endpoint_url" not in chamadas[1]
    assert chamadas[1]["aws_access_key_id"] == "ASIAESTOQUE123"
    assert chamadas[1]["aws_secret_access_key"] == "SECRETESTOQUE"
    assert chamadas[1]["aws_session_token"] == "SESSIONTOKENESTOQUE"

    # 3. LocalStack (dev): usa endpoint_url e fallback 'test' quando chaves estão vazias
    pub_local = SQSEventPublisher(
        queue_name="caixanamao-estoque-atualizado",
        endpoint_url="http://localstack:4566",
        region_name="us-east-1",
    )
    pub_local._obter_cliente()
    assert chamadas[2]["endpoint_url"] == "http://localstack:4566"
    assert chamadas[2]["aws_access_key_id"] == "test"
    assert chamadas[2]["aws_secret_access_key"] == "test"


@contextlib.contextmanager
def _carregar_servico_notificacoes():
    """Importa módulos do servico-notificacoes restaurando `sys.modules['app']` ao final."""
    raiz = Path(__file__).resolve().parents[2] / "servico-notificacoes"
    salvos = {k: v for k, v in sys.modules.items() if k == "app" or k.startswith("app.")}
    for chave in list(salvos):
        sys.modules.pop(chave, None)

    caminho = str(raiz)
    sys.path.insert(0, caminho)
    try:
        yield (
            importlib.import_module("app.channels"),
            importlib.import_module("app.idempotency"),
            importlib.import_module("app.processor"),
            importlib.import_module("app.sqs_consumer"),
        )
    finally:
        if sys.path and sys.path[0] == caminho:
            sys.path.pop(0)
        for chave in [k for k in list(sys.modules) if k == "app" or k.startswith("app.")]:
            sys.modules.pop(chave, None)
        sys.modules.update(salvos)


async def test_e2e_estoque_publisher_para_notificacoes_em_aws_real_iam_role(monkeypatch) -> None:
    """E2E real: servico-estoque (SQSEventPublisher) -> SQS -> servico-notificacoes
    com AWS_ENDPOINT_URL="" e delegação IAM Role (sem chaves dummy 'test').
    """
    fila = "caixanamao-estoque-atualizado"
    queue_url = f"https://sqs.us-east-1.amazonaws.com/123456789012/{fila}"
    mensagens: list[dict[str, Any]] = []
    deletadas: list[tuple[str, str]] = []
    chamadas_boto: list[dict[str, Any]] = []

    class _BrokerFake:
        def get_queue_url(self, *, QueueName: str) -> dict[str, str]:
            assert QueueName == fila
            return {"QueueUrl": queue_url}

        def send_message(
            self,
            *,
            QueueUrl: str,
            MessageBody: str,
            MessageAttributes: dict[str, Any] | None = None,
        ) -> dict[str, str]:
            mensagens.append(
                {
                    "MessageId": "msg-est-1",
                    "ReceiptHandle": "rh-est-1",
                    "Body": MessageBody,
                    "MessageAttributes": MessageAttributes or {},
                    "Attributes": {"ApproximateReceiveCount": "1"},
                }
            )
            return {"MessageId": "msg-est-1"}

        def receive_message(self, **kwargs: Any) -> dict[str, Any]:
            lote = list(mensagens)
            mensagens.clear()
            return {"Messages": lote}

        def delete_message(self, *, QueueUrl: str, ReceiptHandle: str) -> None:
            deletadas.append((QueueUrl, ReceiptHandle))

    broker = _BrokerFake()

    def _fake_boto(service: str, **kwargs: Any) -> _BrokerFake:
        assert service == "sqs"
        chamadas_boto.append(kwargs)
        return broker

    monkeypatch.setattr("boto3.client", _fake_boto)

    item_id = uuid.uuid4()
    pedido_id = uuid.uuid4()
    corr_id = str(uuid.uuid4())
    publisher = SQSEventPublisher(
        queue_name=fila,
        endpoint_url="",
        region_name="us-east-1",
        aws_access_key_id="",
        aws_secret_access_key="",
    )
    evento = novo_evento_estoque_atualizado(
        tipo_movimentacao="RESERVA",
        item_id=item_id,
        pedido_id=pedido_id,
        quantidade=2,
        quantidade_disponivel=1,
        quantidade_reservada=2,
        correlation_id=corr_id,
    )
    await publisher.publicar_estoque_atualizado(evento=evento)
    await publisher.aguardar_publicacoes()

    with _carregar_servico_notificacoes() as (
        mod_channels,
        mod_idempotency,
        mod_processor,
        mod_consumer,
    ):
        monkeypatch.setattr(mod_consumer.boto3, "client", _fake_boto)
        adapter = mod_consumer.Boto3SQSAdapter(
            region_name="us-east-1",
            endpoint_url="",
            wait_time_seconds=0,
        )
        historico = mod_channels.HistoricoNotificacoes()
        processor = mod_processor.EventProcessor(
            idempotency=mod_idempotency.InMemoryIdempotencyStore(),
            channels=[mod_channels.StructuredLogChannel(historico)],
            limiar_estoque_baixo=3,
        )
        worker = mod_consumer.SQSConsumerWorker(
            adapter=adapter,
            processor=processor,
            queues=[fila],
            wait_time_seconds=0,
        )
        recebidas = await worker.consumir_ciclo(fila)

    assert recebidas == 1
    assert deletadas == [(queue_url, "rh-est-1")]
    assert len(chamadas_boto) == 2
    for kwargs in chamadas_boto:
        assert "endpoint_url" not in kwargs
        assert "aws_access_key_id" not in kwargs
        assert "aws_secret_access_key" not in kwargs

    notifs = historico.listar(limit=10)
    assert len(notifs) == 1
    assert notifs[0].tipo.value == "ALERTA_ESTOQUE_BAIXO"
    assert notifs[0].correlation_id == corr_id
    assert notifs[0].detalhes["item_id"] == str(item_id)
