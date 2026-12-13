"""Testes da API HTTP de observabilidade (/health, /metricas, /notificacoes) e WebhookChannel."""

from __future__ import annotations

import uuid

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from app.channels import HistoricoNotificacoes, StructuredLogChannel, WebhookChannel
from app.idempotency import InMemoryIdempotencyStore
from app.main import RuntimeNotificacoes, criar_app
from app.processor import EventProcessor
from app.schemas import Notificacao, SeveridadeNotificacao, TipoNotificacao
from tests.conftest import montar_msg_estoque_atualizado, montar_msg_pedido_criado

pytestmark = pytest.mark.asyncio


async def test_health_metricas_e_filtros_de_notificacoes() -> None:
    historico = HistoricoNotificacoes(max_itens=50)
    store = InMemoryIdempotencyStore()
    processor = EventProcessor(
        idempotency=store,
        channels=[StructuredLogChannel(historico)],
        limiar_estoque_baixo=3,
    )
    runtime = RuntimeNotificacoes(
        historico=historico,
        idempotency=store,
        processor=processor,
        worker=None,
    )
    app = criar_app(runtime=runtime)

    corr_pedido = str(uuid.uuid4())
    corr_esgotado = str(uuid.uuid4())
    await processor.processar_mensagem(
        fila="caixanamao-pedidos-criados",
        mensagem_sqs=montar_msg_pedido_criado(correlation_id=corr_pedido),
    )
    await processor.processar_mensagem(
        fila="caixanamao-estoque-atualizado",
        mensagem_sqs=montar_msg_estoque_atualizado(
            correlation_id=corr_esgotado, quantidade_disponivel=0
        ),
    )

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver") as ac:
        req_corr = str(uuid.uuid4())
        r_health = await ac.get("/health", headers={"X-Correlation-ID": req_corr})
        assert r_health.status_code == 200
        assert r_health.headers["x-correlation-id"] == req_corr
        assert r_health.headers["x-instance-id"]
        assert r_health.json()["service"] == "servico-notificacoes"
        assert r_health.json()["instance_id"] == r_health.headers["x-instance-id"]
        assert r_health.json()["status"] == "ok"
        assert r_health.json()["redis_disponivel"] is True

        r_metricas = await ac.get("/metricas")
        assert r_metricas.status_code == 200
        met = r_metricas.json()
        assert met["totais"]["processadas"] == 2
        assert met["totais"]["alertas_estoque_esgotado"] == 1
        assert met["historico_em_memoria"] == 2

        r_todas = await ac.get("/notificacoes")
        assert r_todas.status_code == 200
        assert r_todas.json()["total"] == 2

        r_criticas = await ac.get("/notificacoes?severidade=CRITICAL")
        assert r_criticas.status_code == 200
        assert r_criticas.json()["total"] == 1
        assert r_criticas.json()["itens"][0]["tipo"] == "ALERTA_ESTOQUE_ESGOTADO"

        r_corr = await ac.get(f"/notificacoes?correlation_id={corr_pedido}")
        assert r_corr.status_code == 200
        assert r_corr.json()["total"] == 1
        assert r_corr.json()["itens"][0]["tipo"] == "CONFIRMACAO_PEDIDO"


async def test_webhook_channel_propaga_headers_e_falha_em_503() -> None:
    capturado: dict[str, object] = {}

    def _handler(request: httpx.Request) -> httpx.Response:
        capturado["url"] = str(request.url)
        capturado["event_id"] = request.headers.get("X-Event-ID")
        capturado["corr"] = request.headers.get("X-Correlation-ID")
        capturado["req"] = request.headers.get("X-Request-ID")
        if capturado.get("falhar"):
            return httpx.Response(503, text="indisponivel")
        return httpx.Response(200, json={"ok": True})

    notif = Notificacao(
        event_id=str(uuid.uuid4()),
        fila_origem="caixanamao-estoque-atualizado",
        tipo=TipoNotificacao.ALERTA_ESTOQUE_ESGOTADO,
        severidade=SeveridadeNotificacao.CRITICAL,
        titulo="Estoque esgotado",
        mensagem="Saldo zerado",
        correlation_id=str(uuid.uuid4()),
        request_id=str(uuid.uuid4()),
    )

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        canal = WebhookChannel("https://hooks.exemplo.local/alertas", http_client=client)
        await canal.enviar(notif)
        assert capturado["url"] == "https://hooks.exemplo.local/alertas"
        assert capturado["event_id"] == notif.event_id
        assert capturado["corr"] == notif.correlation_id
        assert capturado["req"] == notif.request_id

        capturado["falhar"] = True
        with pytest.raises(httpx.HTTPStatusError):
            await canal.enviar(notif)


async def test_historico_consolidado_entre_replicas_via_redis_e_fallback() -> None:
    """Issue #92: duas réplicas consolidam notificações em `notif:historico` no Redis (+ fallback)."""
    import fakeredis.aioredis
    from redis.exceptions import RedisError

    redis_compartilhado = fakeredis.aioredis.FakeRedis(decode_responses=True)
    hist_replica_a = HistoricoNotificacoes(max_itens=3, redis_client=redis_compartilhado)
    hist_replica_b = HistoricoNotificacoes(max_itens=3, redis_client=redis_compartilhado)

    proc_a = EventProcessor(
        idempotency=InMemoryIdempotencyStore(),
        channels=[StructuredLogChannel(hist_replica_a)],
        limiar_estoque_baixo=3,
    )
    proc_b = EventProcessor(
        idempotency=InMemoryIdempotencyStore(),
        channels=[StructuredLogChannel(hist_replica_b)],
        limiar_estoque_baixo=3,
    )

    corr_a = str(uuid.uuid4())
    corr_b = str(uuid.uuid4())
    await proc_a.processar_mensagem(
        fila="caixanamao-pedidos-criados",
        mensagem_sqs=montar_msg_pedido_criado(correlation_id=corr_a),
    )
    await proc_b.processar_mensagem(
        fila="caixanamao-estoque-atualizado",
        mensagem_sqs=montar_msg_estoque_atualizado(
            correlation_id=corr_b, quantidade_disponivel=0
        ),
    )

    # Réplica A enxerga as notificações de ambas as réplicas via GET /notificacoes
    app_a = criar_app(
        runtime=RuntimeNotificacoes(
            historico=hist_replica_a,
            idempotency=InMemoryIdempotencyStore(),
            processor=proc_a,
            worker=None,
        )
    )
    async with AsyncClient(transport=ASGITransport(app=app_a), base_url="http://testserver") as ac:
        resp = await ac.get("/notificacoes")
        assert resp.status_code == 200
        dados = resp.json()
        assert dados["total"] == 2
        corrs = {item["correlation_id"] for item in dados["itens"]}
        assert corrs == {corr_a, corr_b}

    # LTRIM limita a lista no Redis a max_itens (3)
    for _ in range(3):
        await proc_b.processar_mensagem(
            fila="caixanamao-pedidos-criados",
            mensagem_sqs=montar_msg_pedido_criado(),
        )
    assert await redis_compartilhado.llen("notif:historico") == 3

    # Fallback em memória quando o Redis falha
    class _RedisIndisponivel:
        async def lpush(self, *_args, **_kwargs):
            raise RedisError("redis down")

        async def ltrim(self, *_args, **_kwargs):
            raise RedisError("redis down")

        async def lrange(self, *_args, **_kwargs):
            raise RedisError("redis down")

        async def llen(self, *_args, **_kwargs):
            raise RedisError("redis down")

    hist_fallback = HistoricoNotificacoes(max_itens=10, redis_client=_RedisIndisponivel())
    notif_local = Notificacao(
        event_id=str(uuid.uuid4()),
        fila_origem="caixanamao-pedidos-criados",
        tipo=TipoNotificacao.CONFIRMACAO_PEDIDO,
        severidade=SeveridadeNotificacao.INFO,
        titulo="Fallback",
        mensagem="Gravado em memória",
        correlation_id=str(uuid.uuid4()),
        request_id=str(uuid.uuid4()),
    )
    await hist_fallback.registrar_async(notif_local)
    itens_fb = await hist_fallback.listar_async()
    assert len(itens_fb) == 1
    assert itens_fb[0].event_id == notif_local.event_id
    assert await hist_fallback.total_async() == 1
    await redis_compartilhado.aclose()

