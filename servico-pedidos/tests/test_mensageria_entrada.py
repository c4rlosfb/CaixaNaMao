"""Testes da Issue #95 — Fila de Comandos SQS na Entrada (202 Accepted + Competing Consumers + SSE + Auditoria SQS)."""

from __future__ import annotations

import asyncio
import json
import uuid
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import fakeredis
import fakeredis.aioredis
import httpx
import pytest
from botocore.exceptions import ClientError
from httpx import AsyncClient
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.auth.jwt import TokenPayload
from app.clients.audit_client import AuditClient, aguardar_auditorias
from app.clients.estoque_client import EstoqueClient, ReservaResult, StatusReserva
from app.clients.sqs_client import SQSClient
from app.models.pedido import Pedido
from app.services.comando_pedidos_worker import ComandoPedidosWorker, ResultadoComando
from app.services.pedido_eventos import PedidoEventBus, get_pedido_event_bus
from app.tenancy import BARRACA_01_ID, BARRACA_02_ID
from tests.conftest import make_test_token

pytestmark = pytest.mark.asyncio

COXINHA_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")


class InMemoryComandosSQS:
    """Broker SQS Standard em memória para testar Competing Consumers, ACK e DLQ."""

    def __init__(self, max_receive_count: int = 3) -> None:
        self.mensagens: list[dict[str, Any]] = []
        self.dlq: list[dict[str, Any]] = []
        self.deletadas: list[str] = []
        self.max_receive_count = max_receive_count

    def publicar(self, comando: dict[str, Any]) -> bool:
        corr_id = str(comando.get("correlation_id") or uuid.uuid4())
        req_id = str(comando.get("request_id") or uuid.uuid4())
        self.mensagens.append(
            {
                "MessageId": f"msg-{uuid.uuid4().hex[:8]}",
                "ReceiptHandle": f"rh-{uuid.uuid4().hex[:8]}",
                "Body": json.dumps(comando, default=str),
                "ReceiveCount": 0,
                "MessageAttributes": {
                    "correlation_id": {"DataType": "String", "StringValue": corr_id},
                    "request_id": {"DataType": "String", "StringValue": req_id},
                },
            }
        )
        return True

    def obter_ou_garantir_url(self, queue_name: str) -> str:
        return f"https://sqs.us-east-1.amazonaws.com/123456789012/{queue_name}"

    def receber_mensagens(
        self,
        queue_url: str,
        *,
        max_messages: int,
        wait_time_seconds: int,
        visibility_timeout: int,
    ) -> list[dict[str, Any]]:
        entregues: list[dict[str, Any]] = []
        restantes: list[dict[str, Any]] = []
        for msg in self.mensagens:
            if len(entregues) < max_messages:
                msg["ReceiveCount"] = int(msg.get("ReceiveCount", 0)) + 1
                if msg["ReceiveCount"] > self.max_receive_count:
                    self.dlq.append(msg)
                else:
                    entregues.append(dict(msg))
                    restantes.append(msg)
            else:
                restantes.append(msg)
        self.mensagens = restantes
        return entregues

    def deletar_mensagem(self, queue_url: str, receipt_handle: str) -> None:
        self.deletadas.append(receipt_handle)
        self.mensagens = [m for m in self.mensagens if m["ReceiptHandle"] != receipt_handle]


async def test_post_pedidos_async_retorna_202_sem_tocar_estoque_nem_banco(
    client: AsyncClient,
    db_session: AsyncSession,
    mock_estoque_ok: EstoqueClient,
    mock_sqs: SQSClient,
) -> None:
    """Critério 1: POST /pedidos/async retorna 202 Accepted sem chamar gRPC nem gravar em pedidos_db."""
    enfileirados: list[dict[str, Any]] = []
    mock_sqs.publish_comando_pedido = MagicMock(
        side_effect=lambda cmd: (enfileirados.append(cmd) or True)
    )

    corr_id = str(uuid.uuid4())
    tok = make_test_token(role="BARRACA", barraca_id=BARRACA_01_ID)
    headers = {
        "Authorization": f"Bearer {tok}",
        "Idempotency-Key": "async-key-001",
        "X-Correlation-ID": corr_id,
    }
    payload = {
        "itens": [{"item_id": str(COXINHA_ID), "quantidade": 2, "preco_unitario": "5.50"}]
    }

    resp = await client.post("/pedidos/async", json=payload, headers=headers)
    assert resp.status_code == 202
    corpo = resp.json()
    assert corpo["status"] == "ENFILEIRADO"
    assert corpo["correlation_id"] == corr_id
    assert corpo["status_url"] == f"/pedidos/{corpo['pedido_id']}"
    assert corpo["eventos_url"] == f"/pedidos/{corpo['pedido_id']}/eventos"

    # Mesma Idempotency-Key deriva exatamente o mesmo pedido_id determinístico
    resp_replay = await client.post("/pedidos/async", json=payload, headers=headers)
    assert resp_replay.status_code == 202
    assert resp_replay.json()["pedido_id"] == corpo["pedido_id"]

    # Zero chamadas ao servico-estoque e zero linhas em pedidos_db na entrada HTTP
    mock_estoque_ok.check_and_reserve.assert_not_awaited()
    total_db = await db_session.scalar(select(func.count()).select_from(Pedido))
    assert total_db == 0
    assert len(enfileirados) == 2
    assert enfileirados[0]["pedido_id"] == corpo["pedido_id"]


async def test_post_pedidos_async_retorna_503_quando_fila_sqs_indisponivel(
    client: AsyncClient,
    mock_sqs: SQSClient,
) -> None:
    """Se a fila de comandos não aceitar a mensagem, nunca retorna 202 falso-positivo."""
    mock_sqs.publish_comando_pedido = MagicMock(return_value=False)
    tok = make_test_token(role="BARRACA", barraca_id=BARRACA_01_ID)
    resp = await client.post(
        "/pedidos/async",
        json={"itens": [{"item_id": str(COXINHA_ID), "quantidade": 1, "preco_unitario": "5.50"}]},
        headers={"Authorization": f"Bearer {tok}"},
    )
    assert resp.status_code == 503
    assert resp.headers.get("retry-after") == "5"


async def test_competing_consumers_nao_duplicam_pedido_e_notificam_sse(
    client: AsyncClient,
    session_factory: async_sessionmaker,
    mock_estoque_ok: EstoqueClient,
    mock_sqs: SQSClient,
    mock_audit: AuditClient,
) -> None:
    """Critério 2: Réplicas em Competing Consumers processam sem duplicar e confirmam via GET + SSE."""
    from app.main import app

    broker = InMemoryComandosSQS()
    bus = PedidoEventBus()
    app.dependency_overrides[get_pedido_event_bus] = lambda: bus
    mock_sqs.publish_comando_pedido = MagicMock(side_effect=broker.publicar)

    tok = make_test_token(
        role="BARRACA",
        barraca_id=BARRACA_01_ID,
        email="operador@google.com",
        oauth_provider="google",
        auth_method="oauth2",
    )

    try:
        # 1. Enfileira via POST /pedidos/async (202 Accepted)
        r_async = await client.post(
            "/pedidos/async",
            json={
                "itens": [{"item_id": str(COXINHA_ID), "quantidade": 2, "preco_unitario": "5.50"}]
            },
            headers={"Authorization": f"Bearer {tok}", "Idempotency-Key": "competing-001"},
        )
        assert r_async.status_code == 202
        pedido_id = r_async.json()["pedido_id"]

        # Simula entrega duplicada at-least-once do SQS Standard para 2 réplicas concorrentes
        copia_reentrega = dict(broker.mensagens[0])
        copia_reentrega["ReceiptHandle"] = "rh-reentrega-replica-2"

        worker_1 = ComandoPedidosWorker(
            adapter=broker,
            session_factory=session_factory,
            estoque_getter=lambda: mock_estoque_ok,
            sqs_getter=lambda: mock_sqs,
            audit_getter=lambda: mock_audit,
            event_bus=bus,
        )
        worker_2 = ComandoPedidosWorker(
            adapter=broker,
            session_factory=session_factory,
            estoque_getter=lambda: mock_estoque_ok,
            sqs_getter=lambda: mock_sqs,
            audit_getter=lambda: mock_audit,
            event_bus=bus,
        )

        # 2. Abre stream SSE (via query param access_token, compatível com EventSource)
        #    enquanto o worker consome em paralelo
        async def _disparar_workers() -> tuple[int, ResultadoComando]:
            await asyncio.sleep(0.05)
            processados = await worker_1.consumir_ciclo()
            res_dup = await worker_2.processar_mensagem(copia_reentrega)
            return processados, res_dup

        tarefa_workers = asyncio.create_task(_disparar_workers())

        quadros_sse: list[str] = []
        async with client.stream(
            "GET",
            f"/pedidos/{pedido_id}/eventos?access_token={tok}",
        ) as resp_sse:
            assert resp_sse.status_code == 200
            assert "text/event-stream" in resp_sse.headers["content-type"]
            async for linha in resp_sse.aiter_lines():
                if linha:
                    quadros_sse.append(linha)

        processados, res_dup = await tarefa_workers
        assert processados == 1
        assert res_dup == ResultadoComando.DUPLICADO

        texto_sse = "\n".join(quadros_sse)
        assert '"status": "ENFILEIRADO"' in texto_sse
        assert '"status": "CONFIRMADO"' in texto_sse
        assert '"total": "11.00"' in texto_sse

        # 3. Apenas 1 pedido criado em pedidos_db e 1 evento de auditoria emitido
        async with session_factory() as s_check:
            total_pedidos = await s_check.scalar(select(func.count()).select_from(Pedido))
            assert total_pedidos == 1
        assert mock_audit.agendar_evento.call_count == 1

        # 4. GET /pedidos/{pedido_id} retorna 200 CONFIRMADO e isola contra outra barraca
        r_get = await client.get(
            f"/pedidos/{pedido_id}",
            headers={"Authorization": f"Bearer {tok}"},
        )
        assert r_get.status_code == 200
        assert r_get.json()["status"] == "CONFIRMADO"

        tok_outra_barraca = make_test_token(role="BARRACA", barraca_id=BARRACA_02_ID)
        r_sse_cross = await client.get(
            f"/pedidos/{pedido_id}/eventos?access_token={tok_outra_barraca}"
        )
        assert r_sse_cross.status_code == 404
    finally:
        app.dependency_overrides.pop(get_pedido_event_bus, None)


async def test_worker_nao_faz_ack_em_falha_transitoria_e_encaminha_para_dlq(
    session_factory: async_sessionmaker,
    mock_sqs: SQSClient,
    mock_audit: AuditClient,
) -> None:
    """Falhas transitórias (503 / circuito aberto) e poison pills NÃO recebem ACK e vão para a DLQ."""
    broker = InMemoryComandosSQS(max_receive_count=2)
    bus = PedidoEventBus()

    estoque_indisponivel = MagicMock(spec=EstoqueClient)
    estoque_indisponivel.check_and_reserve = AsyncMock(
        return_value=ReservaResult(
            sucesso=False,
            status=StatusReserva.INDISPONIVEL,
            mensagem="Circuito aberto",
        )
    )
    estoque_indisponivel.release_reserva = AsyncMock()

    broker.publicar(
        {
            "pedido_id": str(uuid.uuid4()),
            "vendedor_id": str(uuid.uuid4()),
            "barraca_id": str(BARRACA_01_ID),
            "itens": [{"item_id": str(COXINHA_ID), "quantidade": 1, "preco_unitario": "5.50"}],
        }
    )

    worker = ComandoPedidosWorker(
        adapter=broker,
        session_factory=session_factory,
        estoque_getter=lambda: estoque_indisponivel,
        sqs_getter=lambda: mock_sqs,
        audit_getter=lambda: mock_audit,
        event_bus=bus,
    )

    # 1ª e 2ª tentativas falham com 503 -> sem ACK (deletadas permanece vazia)
    await worker.consumir_ciclo()
    await worker.consumir_ciclo()
    assert broker.deletadas == []
    assert len(broker.dlq) == 0

    # 3ª tentativa excede max_receive_count=2 -> broker move para a DLQ
    await worker.consumir_ciclo()
    assert len(broker.dlq) == 1
    assert broker.deletadas == []


async def test_audit_client_publica_no_sqs_e_mantem_fallback_http() -> None:
    """Item 5: AuditClient publica em caixanamao-auditoria-eventos e faz fallback HTTP quando necessário."""
    sqs_fake = MagicMock()
    sqs_fake.get_queue_url.return_value = {
        "QueueUrl": "https://sqs.us-east-1.amazonaws.com/123456789012/caixanamao-auditoria-eventos"
    }

    ator = TokenPayload(
        sub=str(uuid.uuid4()),
        role="BARRACA",
        barraca_id=str(BARRACA_01_ID),
        email="carlos@google.com",
        nome="Carlos",
        oauth_provider="google",
    )

    # 1. Caminho primário: SQS configurado
    audit_sqs = AuditClient(
        sqs_queue_name="caixanamao-auditoria-eventos",
        sqs_client=sqs_fake,
        internal_token="",
    )
    assert audit_sqs.sqs_configurado is True
    ok_sqs = await audit_sqs.registrar_evento(
        actor=ator,
        acao="PEDIDO_CRIADO",
        recurso_tipo="pedido",
        recurso_id="ped-123",
        detalhes={"total": "11.00", "access_token": "segredo"},
    )
    assert ok_sqs is True
    sqs_fake.send_message.assert_called_once()
    enviado = json.loads(sqs_fake.send_message.call_args.kwargs["MessageBody"])
    assert enviado["event_type"] == "AuditEvent"
    assert enviado["event_id"]
    assert enviado["acao"] == "PEDIDO_CRIADO"
    assert enviado["servico_origem"] == "servico-pedidos"
    assert "access_token" not in enviado["detalhes"]
    assert enviado["detalhes"]["total"] == "11.00"

    # 2. Fallback HTTP quando SQS não está configurado (sqs_queue_name="")
    recebidos_http: list[dict[str, Any]] = []

    def _http_handler(req: httpx.Request) -> httpx.Response:
        recebidos_http.append(json.loads(req.content.decode("utf-8")))
        return httpx.Response(201, json={"id": str(uuid.uuid4()), "sucesso": True})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_http_handler)) as http_mock:
        audit_http = AuditClient(
            base_url="http://auth:8001",
            internal_token="tok-interno",
            sqs_queue_name="",
            http_client=http_mock,
        )
        assert audit_http.sqs_configurado is False
        ok_http = await audit_http.registrar_evento(actor=ator, acao="SYNC_OFFLINE")
        assert ok_http is True
        assert len(recebidos_http) == 1
        assert recebidos_http[0]["acao"] == "SYNC_OFFLINE"

        # 3. Fallback HTTP automático se o SQS falhar em tempo de execução e houver token HTTP
        sqs_quebrado = MagicMock()
        sqs_quebrado.get_queue_url.side_effect = ClientError(
            {"Error": {"Code": "AWS.SimpleQueueService.NonExistentQueue", "Message": "no queue"}},
            "GetQueueUrl",
        )
        audit_resiliente = AuditClient(
            base_url="http://auth:8001",
            internal_token="tok-interno",
            sqs_queue_name="caixanamao-auditoria-eventos",
            sqs_client=sqs_quebrado,
            http_client=http_mock,
        )
        audit_resiliente.agendar_evento(actor=ator, acao="PEDIDO_CANCELADO")
        await aguardar_auditorias()
        assert len(recebidos_http) == 2
        assert recebidos_http[1]["acao"] == "PEDIDO_CANCELADO"


# ---------------------------------------------------------------------------
# Issue #108 — Propagação de estado terminal FALHOU no SSE entre réplicas
# ---------------------------------------------------------------------------


async def test_sse_recebe_falhou_publicado_antes_em_outra_replica_via_redis(
    client: AsyncClient,
    session_factory: async_sessionmaker,
) -> None:
    """Issue #108: estado FALHOU publicado na réplica 1 é entregue imediatamente pela réplica 2."""
    from app.main import app

    server = fakeredis.FakeServer()
    redis_r1 = fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)
    redis_r2 = fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)
    bus_r1 = PedidoEventBus(redis_client=redis_r1, estado_ttl_segundos=600)
    bus_r2 = PedidoEventBus(redis_client=redis_r2, estado_ttl_segundos=600)

    pedido_id = uuid.uuid4()
    vendedor_id = uuid.uuid4()
    corr_id = str(uuid.uuid4())
    await bus_r1.publicar_resultado(
        pedido_id,
        status="FALHOU",
        barraca_id=BARRACA_01_ID,
        vendedor_id=vendedor_id,
        correlation_id=corr_id,
        erro="Estoque insuficiente para o item",
        codigo_http=422,
    )

    tok = make_test_token(role="BARRACA", barraca_id=BARRACA_01_ID)
    app.dependency_overrides[get_pedido_event_bus] = lambda: bus_r2
    try:
        quadros: list[str] = []
        async with client.stream(
            "GET",
            f"/pedidos/{pedido_id}/eventos?access_token={tok}",
        ) as resp:
            assert resp.status_code == 200
            async for linha in resp.aiter_lines():
                if linha:
                    quadros.append(linha)

        texto = "\n".join(quadros)
        assert "event: pedido" in texto
        assert '"status": "FALHOU"' in texto
        assert '"erro": "Estoque insuficiente para o item"' in texto
        assert '"codigo_http": 422' in texto
        assert "event: timeout" not in texto
    finally:
        app.dependency_overrides.pop(get_pedido_event_bus, None)
        await redis_r1.aclose()
        await redis_r2.aclose()


async def test_sse_recebe_falhou_em_voo_de_outra_replica_durante_stream(
    session_factory: async_sessionmaker,
) -> None:
    """Issue #108: SSE aberto na réplica 2 recebe FALHOU publicado pela réplica 1 durante o stream."""
    server = fakeredis.FakeServer()
    redis_r1 = fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)
    redis_r2 = fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)
    bus_r1 = PedidoEventBus(redis_client=redis_r1, estado_ttl_segundos=600)
    bus_r2 = PedidoEventBus(redis_client=redis_r2, estado_ttl_segundos=600)

    pedido_id = uuid.uuid4()
    vendedor_id = uuid.uuid4()
    corr_id = str(uuid.uuid4())
    usuario = TokenPayload(
        sub=str(vendedor_id),
        role="BARRACA",
        barraca_id=str(BARRACA_01_ID),
    )

    async def _publicar_apos_atraso() -> None:
        await asyncio.sleep(0.08)
        await bus_r1.publicar_resultado(
            pedido_id,
            status="FALHOU",
            barraca_id=BARRACA_01_ID,
            vendedor_id=vendedor_id,
            correlation_id=corr_id,
            erro="Estoque insuficiente",
            codigo_http=422,
        )

    tarefa = asyncio.create_task(_publicar_apos_atraso())
    quadros: list[str] = []
    try:
        async for quadro in bus_r2.stream_eventos(
            pedido_id,
            current_user=usuario,
            session_factory=session_factory,
            timeout_segundos=2.0,
            poll_interval_segundos=0.05,
        ):
            quadros.append(quadro)
        await tarefa
    finally:
        await redis_r1.aclose()
        await redis_r2.aclose()

    texto = "".join(quadros)
    assert "event: status" in texto
    assert '"status": "ENFILEIRADO"' in texto
    assert "event: pedido" in texto
    assert '"status": "FALHOU"' in texto
    assert '"erro": "Estoque insuficiente"' in texto
    assert "event: timeout" not in texto


async def test_sse_falhou_compartilhado_respeita_isolamento_multi_tenant(
    session_factory: async_sessionmaker,
) -> None:
    """Issue #108: usuário de outra barraca não recebe estado FALHOU publicado no Redis."""
    server = fakeredis.FakeServer()
    redis_r1 = fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)
    redis_r2 = fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)
    bus_r1 = PedidoEventBus(redis_client=redis_r1, estado_ttl_segundos=600)
    bus_r2 = PedidoEventBus(redis_client=redis_r2, estado_ttl_segundos=600)

    pedido_id = uuid.uuid4()
    await bus_r1.publicar_resultado(
        pedido_id,
        status="FALHOU",
        barraca_id=BARRACA_01_ID,
        vendedor_id=uuid.uuid4(),
        correlation_id=str(uuid.uuid4()),
        erro="Erro restrito à barraca 01",
        codigo_http=422,
    )

    usuario_outra_barraca = TokenPayload(
        sub=str(uuid.uuid4()),
        role="BARRACA",
        barraca_id=str(BARRACA_02_ID),
    )

    try:
        quadros = [
            q
            async for q in bus_r2.stream_eventos(
                pedido_id,
                current_user=usuario_outra_barraca,
                session_factory=session_factory,
                timeout_segundos=1.0,
                poll_interval_segundos=0.05,
            )
        ]
        assert quadros == []
    finally:
        await redis_r1.aclose()
        await redis_r2.aclose()


async def test_pedido_event_bus_fail_open_quando_redis_indisponivel(
    session_factory: async_sessionmaker,
) -> None:
    """Issue #108: falha de conexão no Redis não quebra publicação local nem stream SSE."""

    class _RedisQuebrado:
        async def set(self, *_args: Any, **_kwargs: Any) -> None:
            raise ConnectionError("Redis offline")

        async def get(self, *_args: Any, **_kwargs: Any) -> str | None:
            raise ConnectionError("Redis offline")

    bus = PedidoEventBus(redis_client=_RedisQuebrado())
    pedido_id = uuid.uuid4()
    vendedor_id = uuid.uuid4()
    usuario = TokenPayload(
        sub=str(vendedor_id),
        role="BARRACA",
        barraca_id=str(BARRACA_01_ID),
    )

    resultado = await bus.publicar_resultado(
        pedido_id,
        status="FALHOU",
        barraca_id=BARRACA_01_ID,
        vendedor_id=vendedor_id,
        correlation_id=str(uuid.uuid4()),
        erro="Sem estoque",
        codigo_http=422,
    )
    assert resultado["status"] == "FALHOU"

    quadros = [
        q
        async for q in bus.stream_eventos(
            pedido_id,
            current_user=usuario,
            session_factory=session_factory,
            timeout_segundos=0.5,
            poll_interval_segundos=0.05,
        )
    ]
    assert len(quadros) == 1
    assert '"status": "FALHOU"' in quadros[0]
    assert '"erro": "Sem estoque"' in quadros[0]
