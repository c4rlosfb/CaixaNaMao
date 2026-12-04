"""Testes do Padrão Escrow (cotas por terminal) e lock Redis multi-tenant (issue #51).

Cobre:
- Alocação de cota (UPSERT incremental, lease, saldo insuficiente, item inexistente);
- Concorrência de múltiplos terminais disputando a última cota sem saldo negativo;
- Isolamento multi-tenant no banco e na chave Redis `lock:estoque:{barraca_id}:{item_id}`;
- Consumo offline 100% idempotente por `pedido_id` (e rejeição de divergência);
- Devolução voluntária (parcial/integral) e revogação forçada pelo ADMIN;
- Listagem de cotas por terminal ou global da barraca;
- Chamada ponta a ponta pelos 4 novos RPCs do servidor gRPC real.
"""

from __future__ import annotations

import asyncio
import uuid

import grpc
import pytest
import pytest_asyncio
from sqlalchemy import select

from app.grpc_server.server import montar_servidor_grpc
from app.locking.redis_lock import LockIndisponivelError, RedisLockManager
from app.models.enums import TipoMovimentacao
from app.models.item import Item
from app.models.movimentacao import Movimentacao
from app.services.estoque_service import (
    EstoqueService,
    StatusAlocacaoCota,
    StatusConsumoCota,
    StatusDevolucaoCota,
)
from app.tenancy import BARRACA_01_ID, BARRACA_02_ID


class _RedisForaDoAr:
    async def set(self, *args, **kwargs):
        raise OSError("redis indisponível")

    async def eval(self, *args, **kwargs):
        raise OSError("redis indisponível")

    async def get(self, *args, **kwargs):
        raise OSError("redis indisponível")


# ---------------------------------------------------------------------------
# Lock Redis Multi-Tenant (ADR-008)
# ---------------------------------------------------------------------------
async def test_redis_lock_chave_inclui_barraca_id_e_nao_colide_entre_tenants(redis_fake) -> None:
    lock = RedisLockManager(redis_fake, ttl_seconds=5)
    item_id = uuid.uuid4()
    req_a = uuid.uuid4()
    req_b = uuid.uuid4()

    assert lock.chave(item_id, BARRACA_01_ID) == f"lock:estoque:{BARRACA_01_ID}:{item_id}"
    assert lock.chave(item_id, BARRACA_02_ID) == f"lock:estoque:{BARRACA_02_ID}:{item_id}"

    assert await lock.adquirir(item_id, req_a, barraca_id=BARRACA_01_ID) is True
    assert await lock.adquirir(item_id, req_b, barraca_id=BARRACA_02_ID) is True
    assert await lock.confirmar_posse(item_id, req_a, barraca_id=BARRACA_01_ID) is True
    assert await lock.confirmar_posse(item_id, req_b, barraca_id=BARRACA_02_ID) is True

    assert await lock.liberar(item_id, req_a, barraca_id=BARRACA_01_ID) is True
    assert await lock.confirmar_posse(item_id, req_b, barraca_id=BARRACA_02_ID) is True


# ---------------------------------------------------------------------------
# Alocação, Consumo, Devolução, Revogação e Listagem (camada de domínio)
# ---------------------------------------------------------------------------
async def test_ciclo_completo_escrow_preserva_invariante(
    session, lock_manager, publisher, item_factory
) -> None:
    """Aloca -> consome offline (idempotente) -> devolve sobra; saldo final fecha exato."""
    item = await item_factory(quantidade=10, nome="Coxinha", barraca_id=BARRACA_01_ID)
    terminal_id = uuid.uuid4()
    servico = EstoqueService(session, lock_manager, publisher)

    # 1. Aloca 4 e depois +2 (UPSERT incremental -> cota 6, disponivel 4, reservada 6)
    r1 = await servico.alocar_cota(
        barraca_id=BARRACA_01_ID,
        terminal_id=terminal_id,
        itens=[(item.id, 4)],
        request_uuid=uuid.uuid4(),
        ttl_segundos=3600,
    )
    assert r1.status is StatusAlocacaoCota.CONFIRMADO
    assert len(r1.cotas) == 1
    assert r1.cotas[0].quantidade_alocada == 4

    r2 = await servico.alocar_cota(
        barraca_id=BARRACA_01_ID,
        terminal_id=terminal_id,
        itens=[(item.id, 2)],
        request_uuid=uuid.uuid4(),
    )
    assert r2.status is StatusAlocacaoCota.CONFIRMADO
    assert r2.cotas[0].quantidade_alocada == 6

    await session.refresh(item)
    assert item.quantidade_disponivel == 4
    assert item.quantidade_reservada == 6

    # 2. Venda offline de 3 unidades + retry idempotente com mesmo pedido_id
    pedido_offline = uuid.uuid4()
    c1 = await servico.confirmar_consumo_cota(
        barraca_id=BARRACA_01_ID,
        terminal_id=terminal_id,
        itens=[(item.id, 3)],
        pedido_id=pedido_offline,
        request_uuid=uuid.uuid4(),
    )
    assert c1.status is StatusConsumoCota.CONFIRMADO
    assert c1.ja_processado is False
    assert c1.cotas[0].quantidade_alocada == 3

    c2 = await servico.confirmar_consumo_cota(
        barraca_id=BARRACA_01_ID,
        terminal_id=terminal_id,
        itens=[(item.id, 3)],
        pedido_id=pedido_offline,
        request_uuid=uuid.uuid4(),
    )
    assert c2.status is StatusConsumoCota.JA_PROCESSADO
    assert c2.sucesso is True
    assert c2.ja_processado is True
    assert c2.cotas[0].quantidade_alocada == 3

    # 3. Devolução integral das 3 unidades restantes (itens=[])
    d1 = await servico.devolver_ou_revogar_cota(
        barraca_id=BARRACA_01_ID,
        terminal_id=terminal_id,
        itens=[],
        motivo="DEVOLUCAO_VOLUNTARIA",
        request_uuid=uuid.uuid4(),
    )
    assert d1.status is StatusDevolucaoCota.CONFIRMADO
    assert d1.cotas == ()

    # Invariante final: 10 iniciais - 3 vendidas = 7 disponíveis, 0 reservadas
    await session.refresh(item)
    assert item.quantidade_disponivel == 7
    assert item.quantidade_reservada == 0


async def test_concorrencia_dois_terminais_disputando_ultima_cota(
    session_factory, lock_manager, publisher
) -> None:
    """Dois terminais da mesma barraca disputam a última unidade: apenas 1 aloca, saldo >= 0."""
    async with session_factory() as s:
        item = Item(
            barraca_id=BARRACA_01_ID,
            nome="Água mineral",
            quantidade_disponivel=1,
            quantidade_reservada=0,
        )
        s.add(item)
        await s.commit()
        item_id = item.id

    async def _tentar(terminal_id: uuid.UUID):
        async with session_factory() as s:
            servico = EstoqueService(s, lock_manager, publisher)
            return await servico.alocar_cota(
                barraca_id=BARRACA_01_ID,
                terminal_id=terminal_id,
                itens=[(item_id, 1)],
                request_uuid=uuid.uuid4(),
            )

    t1, t2 = uuid.uuid4(), uuid.uuid4()
    res1, res2 = await asyncio.gather(_tentar(t1), _tentar(t2))

    sucessos = [r for r in (res1, res2) if r.sucesso]
    falhas = [r for r in (res1, res2) if not r.sucesso]
    assert len(sucessos) == 1
    assert len(falhas) == 1
    assert falhas[0].status in (
        StatusAlocacaoCota.ESTOQUE_INSUFICIENTE,
        StatusAlocacaoCota.ESTOQUE_BLOQUEADO,
    )

    async with session_factory() as s:
        item_final = await s.get(Item, item_id)
        assert item_final is not None
        assert item_final.quantidade_disponivel == 0
        assert item_final.quantidade_reservada == 1


async def test_isolamento_multitenant_alocacao_e_listagem(
    session, lock_manager, publisher, item_factory
) -> None:
    item_b1 = await item_factory(quantidade=10, nome="Coxinha B1", barraca_id=BARRACA_01_ID)
    item_b2 = await item_factory(quantidade=10, nome="Suco B2", barraca_id=BARRACA_02_ID)
    b1_id, b2_id = item_b1.id, item_b2.id
    t1, t2 = uuid.uuid4(), uuid.uuid4()
    servico = EstoqueService(session, lock_manager, publisher)

    # Barraca 02 não pode alocar item da Barraca 01
    proibida = await servico.alocar_cota(
        barraca_id=BARRACA_02_ID,
        terminal_id=t2,
        itens=[(b1_id, 1)],
        request_uuid=uuid.uuid4(),
    )
    assert proibida.status is StatusAlocacaoCota.ITEM_NAO_ENCONTRADO

    # Cada barraca aloca do próprio item
    assert (
        await servico.alocar_cota(
            barraca_id=BARRACA_01_ID,
            terminal_id=t1,
            itens=[(b1_id, 3)],
            request_uuid=uuid.uuid4(),
        )
    ).sucesso
    assert (
        await servico.alocar_cota(
            barraca_id=BARRACA_02_ID,
            terminal_id=t2,
            itens=[(b2_id, 4)],
            request_uuid=uuid.uuid4(),
        )
    ).sucesso

    cotas_b1 = await servico.listar_cotas(BARRACA_01_ID)
    cotas_b2 = await servico.listar_cotas(BARRACA_02_ID)
    assert [(c.item_id, c.quantidade_alocada) for c in cotas_b1] == [(b1_id, 3)]
    assert [(c.item_id, c.quantidade_alocada) for c in cotas_b2] == [(b2_id, 4)]


async def test_revogacao_admin_registra_tipo_correto_no_ledger(
    session, lock_manager, publisher, item_factory
) -> None:
    item = await item_factory(quantidade=8, nome="Pastel", barraca_id=BARRACA_01_ID)
    terminal_quebrado = uuid.uuid4()
    servico = EstoqueService(session, lock_manager, publisher)

    assert (
        await servico.alocar_cota(
            barraca_id=BARRACA_01_ID,
            terminal_id=terminal_quebrado,
            itens=[(item.id, 5)],
            request_uuid=uuid.uuid4(),
        )
    ).sucesso

    req_revogacao = uuid.uuid4()
    rev = await servico.devolver_ou_revogar_cota(
        barraca_id=BARRACA_01_ID,
        terminal_id=terminal_quebrado,
        itens=[],
        motivo="REVOGACAO_ADMIN",
        request_uuid=req_revogacao,
    )
    assert rev.status is StatusDevolucaoCota.CONFIRMADO
    assert rev.cotas == ()

    await session.refresh(item)
    assert item.quantidade_disponivel == 8
    assert item.quantidade_reservada == 0

    mov = await session.scalar(
        select(Movimentacao).where(
            Movimentacao.pedido_id == req_revogacao,
            Movimentacao.tipo == TipoMovimentacao.REVOGACAO_ADMIN.value,
        )
    )
    assert mov is not None
    assert mov.quantidade == 5
    assert mov.barraca_id == BARRACA_01_ID


async def test_consumo_divergente_e_cota_insuficiente(
    session, lock_manager, publisher, item_factory
) -> None:
    item = await item_factory(quantidade=5, nome="Refri", barraca_id=BARRACA_01_ID)
    terminal_id = uuid.uuid4()
    servico = EstoqueService(session, lock_manager, publisher)

    await servico.alocar_cota(
        barraca_id=BARRACA_01_ID,
        terminal_id=terminal_id,
        itens=[(item.id, 2)],
        request_uuid=uuid.uuid4(),
    )

    insuf = await servico.confirmar_consumo_cota(
        barraca_id=BARRACA_01_ID,
        terminal_id=terminal_id,
        itens=[(item.id, 3)],
        pedido_id=uuid.uuid4(),
        request_uuid=uuid.uuid4(),
    )
    assert insuf.status is StatusConsumoCota.COTA_INSUFICIENTE
    assert insuf.sucesso is False

    pedido_id = uuid.uuid4()
    ok = await servico.confirmar_consumo_cota(
        barraca_id=BARRACA_01_ID,
        terminal_id=terminal_id,
        itens=[(item.id, 1)],
        pedido_id=pedido_id,
        request_uuid=uuid.uuid4(),
    )
    assert ok.status is StatusConsumoCota.CONFIRMADO

    conflito = await servico.confirmar_consumo_cota(
        barraca_id=BARRACA_01_ID,
        terminal_id=terminal_id,
        itens=[(item.id, 2)],
        pedido_id=pedido_id,
        request_uuid=uuid.uuid4(),
    )
    assert conflito.status is StatusConsumoCota.CONFLITO_IDEMPOTENCIA


async def test_alocacao_fail_closed_quando_redis_indisponivel(
    session, publisher, item_factory
) -> None:
    item = await item_factory(quantidade=5, barraca_id=BARRACA_01_ID)
    lock_quebrado = RedisLockManager(_RedisForaDoAr(), ttl_seconds=5)
    servico = EstoqueService(session, lock_quebrado, publisher)

    res = await servico.alocar_cota(
        barraca_id=BARRACA_01_ID,
        terminal_id=uuid.uuid4(),
        itens=[(item.id, 1)],
        request_uuid=uuid.uuid4(),
    )
    assert res.status is StatusAlocacaoCota.ESTOQUE_BLOQUEADO
    assert res.sucesso is False
    # Confirma que LockIndisponivelError não vaza sem tratamento
    assert isinstance(LockIndisponivelError("ok"), RuntimeError)


# ---------------------------------------------------------------------------
# Testes gRPC ponta a ponta para os 4 novos RPCs de Escrow
# ---------------------------------------------------------------------------
estoque_pb2 = pytest.importorskip("estoque_pb2", reason="stubs gRPC não gerados")
estoque_pb2_grpc = pytest.importorskip("estoque_pb2_grpc", reason="stubs gRPC não gerados")


@pytest_asyncio.fixture
async def stub_escrow(session_factory, lock_manager, publisher):
    servidor = montar_servidor_grpc(
        session_factory=session_factory,
        lock_manager=lock_manager,
        publisher=publisher,
        host="127.0.0.1",
        port=0,
    )
    await servidor.servidor.start()
    try:
        async with grpc.aio.insecure_channel(f"127.0.0.1:{servidor.porta}") as canal:
            yield estoque_pb2_grpc.EstoqueServiceStub(canal)
    finally:
        await servidor.servidor.stop(grace=None)


async def test_rpcs_escrow_ponta_a_ponta(session, stub_escrow, item_factory) -> None:
    item = await item_factory(quantidade=10, nome="Coxinha gRPC", barraca_id=BARRACA_01_ID)
    terminal_id = str(uuid.uuid4())
    barraca_id = str(BARRACA_01_ID)

    # 1. AlocarCotaTerminal
    aloc = await stub_escrow.AlocarCotaTerminal(
        estoque_pb2.AlocarCotaRequest(
            barraca_id=barraca_id,
            terminal_id=terminal_id,
            itens=[estoque_pb2.ItemQuantidade(item_id=str(item.id), quantidade=5)],
            request_uuid=str(uuid.uuid4()),
            ttl_segundos=1800,
        )
    )
    assert aloc.sucesso is True
    assert aloc.status == "CONFIRMADO"
    assert len(aloc.cotas) == 1
    assert aloc.cotas[0].quantidade_alocada == 5
    assert aloc.cotas[0].expira_em.endswith("Z")

    # 2. ListarCotasBarraca (sem terminal_id -> todas da barraca)
    lista = await stub_escrow.ListarCotasBarraca(
        estoque_pb2.ListarCotasRequest(barraca_id=barraca_id)
    )
    assert len(lista.cotas) == 1
    assert lista.cotas[0].terminal_id == terminal_id

    # 3. ConfirmarConsumoCota (idempotente por pedido_id)
    pedido_id = str(uuid.uuid4())
    req_cons = estoque_pb2.ConfirmarConsumoCotaRequest(
        barraca_id=barraca_id,
        terminal_id=terminal_id,
        itens=[estoque_pb2.ItemQuantidade(item_id=str(item.id), quantidade=2)],
        pedido_id=pedido_id,
        request_uuid=str(uuid.uuid4()),
    )
    cons1 = await stub_escrow.ConfirmarConsumoCota(req_cons)
    assert cons1.sucesso is True
    assert cons1.status == "CONFIRMADO"
    assert cons1.ja_processado is False
    assert cons1.cotas[0].quantidade_alocada == 3

    cons2 = await stub_escrow.ConfirmarConsumoCota(req_cons)
    assert cons2.sucesso is True
    assert cons2.status == "JA_PROCESSADO"
    assert cons2.ja_processado is True
    assert cons2.cotas[0].quantidade_alocada == 3

    # 4. DevolverOuRevogarCota (REVOGACAO_ADMIN devolve as 3 restantes)
    dev = await stub_escrow.DevolverOuRevogarCota(
        estoque_pb2.DevolverCotaRequest(
            barraca_id=barraca_id,
            terminal_id=terminal_id,
            motivo="REVOGACAO_ADMIN",
            request_uuid=str(uuid.uuid4()),
        )
    )
    assert dev.sucesso is True
    assert dev.status == "CONFIRMADO"
    assert len(dev.cotas) == 0

    await session.refresh(item)
    assert item.quantidade_disponivel == 8
    assert item.quantidade_reservada == 0


async def test_rpcs_escrow_rejeitam_barraca_id_vazio(stub_escrow) -> None:
    with pytest.raises(grpc.aio.AioRpcError) as exc:
        await stub_escrow.ListarCotasBarraca(estoque_pb2.ListarCotasRequest(barraca_id=""))
    assert exc.value.code() == grpc.StatusCode.INVALID_ARGUMENT
