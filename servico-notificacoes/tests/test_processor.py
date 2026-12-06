"""Testes unitários do EventProcessor (contratos, alertas, idempotência e falhas)."""

from __future__ import annotations

import asyncio
import json
import uuid
from unittest.mock import AsyncMock

import pytest

from app.channels import HistoricoNotificacoes, StructuredLogChannel
from app.idempotency import InMemoryIdempotencyStore
from app.processor import EventProcessor, ResultadoProcessamento
from app.schemas import SeveridadeNotificacao, TipoNotificacao
from tests.conftest import montar_msg_estoque_atualizado, montar_msg_pedido_criado

pytestmark = pytest.mark.asyncio


async def test_processar_pedido_criado_gera_notificacao_correlacionada(
    processor: EventProcessor,
    historico: HistoricoNotificacoes,
) -> None:
    corr_id = str(uuid.uuid4())
    req_id = str(uuid.uuid4())
    msg = montar_msg_pedido_criado(correlation_id=corr_id, request_id=req_id, total="35.50")

    res = await processor.processar_mensagem(
        fila="caixanamao-pedidos-criados",
        mensagem_sqs=msg,
    )

    assert res is ResultadoProcessamento.PROCESSADO
    itens = historico.listar()
    assert len(itens) == 1
    notif = itens[0]
    assert notif.tipo is TipoNotificacao.CONFIRMACAO_PEDIDO
    assert notif.severidade is SeveridadeNotificacao.INFO
    assert notif.correlation_id == corr_id
    assert notif.request_id == req_id
    assert "35.50" in notif.mensagem
    assert processor.metricas.obter("caixanamao-pedidos-criados").processadas == 1


async def test_estoque_atualizado_classifica_normal_baixo_e_esgotado(
    processor: EventProcessor,
    historico: HistoricoNotificacoes,
) -> None:
    fila = "caixanamao-estoque-atualizado"

    # 1. Saldo normal (> limiar 3) -> INFO / ATUALIZACAO_ESTOQUE
    r1 = await processor.processar_mensagem(
        fila=fila,
        mensagem_sqs=montar_msg_estoque_atualizado(quantidade_disponivel=10),
    )
    # 2. Saldo baixo (<= 3 e > 0) -> WARNING / ALERTA_ESTOQUE_BAIXO
    r2 = await processor.processar_mensagem(
        fila=fila,
        mensagem_sqs=montar_msg_estoque_atualizado(quantidade_disponivel=2),
    )
    # 3. Saldo zerado (0) -> CRITICAL / ALERTA_ESTOQUE_ESGOTADO
    r3 = await processor.processar_mensagem(
        fila=fila,
        mensagem_sqs=montar_msg_estoque_atualizado(quantidade_disponivel=0),
    )

    assert [r1, r2, r3] == [ResultadoProcessamento.PROCESSADO] * 3

    notifs = historico.listar()
    assert len(notifs) == 3
    # deque.appendleft mantém mais recente primeiro
    assert notifs[0].tipo is TipoNotificacao.ALERTA_ESTOQUE_ESGOTADO
    assert notifs[0].severidade is SeveridadeNotificacao.CRITICAL
    assert notifs[1].tipo is TipoNotificacao.ALERTA_ESTOQUE_BAIXO
    assert notifs[1].severidade is SeveridadeNotificacao.WARNING
    assert notifs[2].tipo is TipoNotificacao.ATUALIZACAO_ESTOQUE
    assert notifs[2].severidade is SeveridadeNotificacao.INFO

    m = processor.metricas.obter(fila)
    assert m.processadas == 3
    assert m.alertas_estoque_baixo == 1
    assert m.alertas_estoque_esgotado == 1


async def test_idempotencia_ignora_redelivery_com_mesmo_event_id(
    processor: EventProcessor,
    historico: HistoricoNotificacoes,
) -> None:
    event_id = str(uuid.uuid4())
    msg = montar_msg_pedido_criado(event_id=event_id)

    r1 = await processor.processar_mensagem(fila="caixanamao-pedidos-criados", mensagem_sqs=msg)
    r2 = await processor.processar_mensagem(fila="caixanamao-pedidos-criados", mensagem_sqs=msg)
    r3 = await processor.processar_mensagem(fila="caixanamao-pedidos-criados", mensagem_sqs=msg)

    assert r1 is ResultadoProcessamento.PROCESSADO
    assert r2 is ResultadoProcessamento.DUPLICADO
    assert r3 is ResultadoProcessamento.DUPLICADO
    assert historico.total() == 1
    m = processor.metricas.obter("caixanamao-pedidos-criados")
    assert m.recebidas == 3
    assert m.processadas == 1
    assert m.duplicadas == 2


async def test_poison_pills_sao_rejeitadas_sem_despachar_notificacao(
    processor: EventProcessor,
    historico: HistoricoNotificacoes,
) -> None:
    fila = "caixanamao-pedidos-criados"
    casos = [
        {"MessageId": "m1"},  # Body ausente
        {"MessageId": "m2", "Body": "{json-quebrado"},
        {"MessageId": "m3", "Body": json.dumps(["nao-eh-objeto"])},
        {"MessageId": "m4", "Body": json.dumps({"event_id": "1", "event_type": "Desconhecido"})},
        {
            "MessageId": "m5",
            "Body": json.dumps(
                {
                    "event_id": "2",
                    "event_type": "PedidoCriado",
                    "payload": {"pedido_id": "nao-uuid", "itens": []},
                }
            ),
        },
    ]

    for msg in casos:
        res = await processor.processar_mensagem(fila=fila, mensagem_sqs=msg)
        assert res is ResultadoProcessamento.POISON_PILL

    assert historico.total() == 0
    assert processor.metricas.obter(fila).poison_pills == len(casos)


async def test_erro_transitorio_no_canal_nao_marca_event_id_e_permite_retry(
    idempotency_store: InMemoryIdempotencyStore,
    historico: HistoricoNotificacoes,
) -> None:
    canal_instavel = AsyncMock()
    canal_instavel.enviar = AsyncMock(side_effect=[RuntimeError("webhook 503"), None])

    proc = EventProcessor(
        idempotency=idempotency_store,
        channels=[canal_instavel, StructuredLogChannel(historico)],
    )
    event_id = str(uuid.uuid4())
    msg = montar_msg_pedido_criado(event_id=event_id)

    # 1ª tentativa falha no canal -> não marca processado (SQS reentrega depois)
    r1 = await proc.processar_mensagem(fila="caixanamao-pedidos-criados", mensagem_sqs=msg)
    assert r1 is ResultadoProcessamento.ERRO_TRANSITORIO
    assert await idempotency_store.ja_processado(event_id) is False
    assert historico.total() == 0

    # 2ª tentativa (redelivery SQS) -> canal recuperado -> sucesso e marca processado
    r2 = await proc.processar_mensagem(fila="caixanamao-pedidos-criados", mensagem_sqs=msg)
    assert r2 is ResultadoProcessamento.PROCESSADO
    assert await idempotency_store.ja_processado(event_id) is True
    assert historico.total() == 1


async def test_correlacao_recuperada_de_message_attributes_quando_ausente_no_body(
    processor: EventProcessor,
    historico: HistoricoNotificacoes,
) -> None:
    corr_attr = str(uuid.uuid4())
    msg = montar_msg_pedido_criado(correlation_id=corr_attr)
    body = json.loads(msg["Body"])
    body.pop("correlation_id")
    msg["Body"] = json.dumps(body)

    res = await processor.processar_mensagem(fila="caixanamao-pedidos-criados", mensagem_sqs=msg)
    assert res is ResultadoProcessamento.PROCESSADO
    assert historico.listar()[0].correlation_id == corr_attr


async def test_idempotencia_atomica_sob_concorrencia_entre_dois_processadores() -> None:
    """Regressão do review do PR #71: duas entregas simultâneas do mesmo event_id enviam só 1x."""
    store = InMemoryIdempotencyStore()
    enviadas: list[str] = []

    class CanalLento:
        async def enviar(self, notificacao) -> None:
            # Simula latência de I/O (ex.: webhook) durante o envio
            await asyncio.sleep(0.05)
            enviadas.append(notificacao.event_id)

    proc_a = EventProcessor(idempotency=store, channels=[CanalLento()])
    proc_b = EventProcessor(idempotency=store, channels=[CanalLento()])

    event_id = str(uuid.uuid4())
    msg = montar_msg_pedido_criado(event_id=event_id)

    res_a, res_b = await asyncio.gather(
        proc_a.processar_mensagem(fila="caixanamao-pedidos-criados", mensagem_sqs=msg),
        proc_b.processar_mensagem(fila="caixanamao-pedidos-criados", mensagem_sqs=msg),
    )

    assert {res_a, res_b} == {
        ResultadoProcessamento.PROCESSADO,
        ResultadoProcessamento.DUPLICADO,
    }
    assert enviadas == [event_id]
