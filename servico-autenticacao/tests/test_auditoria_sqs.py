"""Testes do consumidor SQS de auditoria e da sessão de leitura (issue #96)."""

from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import func, select

from app.models.entities import AuditLog
from app.services.auditoria_worker import (
    AuditoriaWorker,
    ResultadoAuditoria,
)

pytestmark = pytest.mark.asyncio


def _payload(dados: dict, *, event_id: uuid.UUID | None = None) -> dict:
    return {
        "actor_email": "vendedor@exemplo.com",
        "actor_nome": "Vendedor",
        "oauth_provider": "local",
        "role": "BARRACA",
        "barraca_id": str(dados["barraca01_id"]),
        "loja_id": str(dados["loja_id"]),
        "servico_origem": "servico-pedidos",
        "acao": "PEDIDO_CRIADO",
        "recurso_tipo": "pedido",
        "recurso_id": str(uuid.uuid4()),
        "detalhes": {"total": "11.00", "itens": 2},
        "correlation_id": str(uuid.uuid4()),
        "request_id": str(uuid.uuid4()),
        "sucesso": True,
    }


def _mensagem(dados: dict, *, event_id: uuid.UUID | None = None, receipt: str = "r1") -> dict:
    event_id = event_id or uuid.uuid4()
    payload = _payload(dados, event_id=event_id)
    corpo = {
        "event_id": str(event_id),
        "event_type": "AuditEvent",
        "timestamp": "2026-12-13T00:00:00+00:00",
        "payload": payload,
        **payload,
    }
    return {"Body": json.dumps(corpo), "ReceiptHandle": receipt}


class FakeAdapter:
    def __init__(self, mensagens: list[dict]) -> None:
        self.mensagens = mensagens
        self.deletadas: list[str] = []

    def obter_ou_garantir_url(self, queue_name: str) -> str:
        return f"http://fake/{queue_name}"

    def receber_mensagens(self, *_args, **_kwargs) -> list[dict]:
        return list(self.mensagens)

    def deletar_mensagem(self, _url: str, receipt_handle: str) -> None:
        self.deletadas.append(receipt_handle)


def _worker(adapter: FakeAdapter, session_factory) -> AuditoriaWorker:
    return AuditoriaWorker(
        adapter=adapter,
        queue_name="caixanamao-auditoria-eventos-test",
        session_factory=session_factory,
        wait_time_seconds=0,
        max_messages=10,
        visibility_timeout=30,
    )


async def test_health_expoe_status_do_consumidor(client) -> None:
    resposta = await client.get("/health")

    assert resposta.status_code == 200
    status = resposta.json()["auditoria_sqs"]
    assert status["fila"] == "caixanamao-auditoria-eventos"
    assert status["ativo"] is False  # sem SQS configurado no harness
    assert "contadores" in status


async def test_evento_sqs_e_gravado_e_reentrega_e_idempotente(
    session_factory, dados: dict
) -> None:
    adapter = FakeAdapter([])
    worker = _worker(adapter, session_factory)
    mensagem = _mensagem(dados)
    event_id = uuid.UUID(json.loads(mensagem["Body"])["event_id"])

    primeiro = await worker.processar_mensagem(mensagem)
    segundo = await worker.processar_mensagem(mensagem)

    assert primeiro == ResultadoAuditoria.GRAVADO
    assert segundo == ResultadoAuditoria.DUPLICADO
    assert worker.status()["contadores"]["gravados"] == 1
    assert worker.status()["contadores"]["duplicados"] == 1

    async with session_factory() as sessao:
        total = (await sessao.execute(select(func.count()).select_from(AuditLog))).scalar_one()
        evento = await sessao.get(AuditLog, event_id)

    assert total == 1
    assert evento is not None
    assert evento.acao == "PEDIDO_CRIADO"
    assert evento.actor_email == "vendedor@exemplo.com"
    assert evento.loja_id == dados["loja_id"]
    assert evento.detalhes["total"] == "11.00"


async def test_mensagem_invalida_nao_e_gravada_nem_recebe_ack(
    session_factory, dados: dict
) -> None:
    adapter = FakeAdapter([{"Body": "{", "ReceiptHandle": "invalida"}])
    worker = _worker(adapter, session_factory)

    assert await worker.consumir_ciclo() == 1

    async with session_factory() as sessao:
        total = (await sessao.execute(select(func.count()).select_from(AuditLog))).scalar_one()
    assert total == 0
    assert adapter.deletadas == []
    assert worker.status()["contadores"]["falhas"] == 1


async def test_ciclo_faz_ack_somente_das_mensagens_validas(
    session_factory, dados: dict
) -> None:
    adapter = FakeAdapter([_mensagem(dados, receipt="ok"), {"Body": "nao-json", "ReceiptHandle": "ruim"}])
    worker = _worker(adapter, session_factory)

    assert await worker.consumir_ciclo() == 2

    assert adapter.deletadas == ["ok"]
    async with session_factory() as sessao:
        total = (await sessao.execute(select(func.count()).select_from(AuditLog))).scalar_one()
    assert total == 1


async def test_evento_sem_event_id_e_rejeitado_como_poison(
    session_factory, dados: dict
) -> None:
    payload = _payload(dados)
    mensagem = {"Body": json.dumps(payload), "ReceiptHandle": "sem-id"}
    worker = _worker(FakeAdapter([]), session_factory)

    assert await worker.processar_mensagem(mensagem) == ResultadoAuditoria.ERRO_PERSISTENTE


async def test_usuario_inexistente_e_rejeitado_sem_gravar(session_factory, dados: dict) -> None:
    mensagem = _mensagem(dados)
    corpo = json.loads(mensagem["Body"])
    corpo["payload"]["usuario_id"] = str(uuid.uuid4())
    corpo["usuario_id"] = corpo["payload"]["usuario_id"]
    mensagem["Body"] = json.dumps(corpo)
    worker = _worker(FakeAdapter([]), session_factory)

    assert await worker.processar_mensagem(mensagem) == ResultadoAuditoria.ERRO_PERSISTENTE

    async with session_factory() as sessao:
        total = (await sessao.execute(select(func.count()).select_from(AuditLog))).scalar_one()
    assert total == 0
