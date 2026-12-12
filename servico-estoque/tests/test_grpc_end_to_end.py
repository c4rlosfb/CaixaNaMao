"""Teste ponta a ponta do servidor gRPC: sobe o servidor real e chama pelo contrato.

Prova que `shared-protos/estoque.proto` é efetivamente servido pelo
`servico-estoque` — incluindo o mapeamento de status do contrato e os códigos
de erro gRPC. Requer os stubs gerados (`scripts/gerar_stubs.sh`); sem eles o
módulo é pulado.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import grpc
import pytest
import pytest_asyncio
from sqlalchemy import func, select

from app.config import settings
from app.demo_seed import ITENS_SEED_DEMO
from app.grpc_server.server import montar_servidor_grpc
from app.models.cota_terminal import CotaTerminal
from app.models.item import Item

estoque_pb2 = pytest.importorskip("estoque_pb2", reason="stubs gRPC não gerados")
estoque_pb2_grpc = pytest.importorskip("estoque_pb2_grpc", reason="stubs gRPC não gerados")


@pytest_asyncio.fixture
async def servidor_grpc(session_factory, lock_manager, publisher):
    estoque_grpc = montar_servidor_grpc(
        session_factory=session_factory,
        lock_manager=lock_manager,
        publisher=publisher,
        host="127.0.0.1",
        port=0,  # porta efêmera — evita conflito entre execuções
    )
    await estoque_grpc.servidor.start()
    yield estoque_grpc
    await estoque_grpc.servidor.stop(grace=None)


@pytest_asyncio.fixture
async def stub(servidor_grpc):
    async with grpc.aio.insecure_channel(f"127.0.0.1:{servidor_grpc.porta}") as canal:
        yield estoque_pb2_grpc.EstoqueServiceStub(canal)


async def test_check_and_reserve_pelo_contrato(session, stub, item_factory):
    item = await item_factory(quantidade=5)

    resposta = await stub.CheckAndReserve(
        estoque_pb2.ReservaRequest(
            item_id=str(item.id),
            quantidade=2,
            pedido_id=str(uuid.uuid4()),
            request_uuid=str(uuid.uuid4()),
        )
    )

    assert resposta.sucesso is True
    assert resposta.status == "CONFIRMADO"
    await session.refresh(item)
    assert item.quantidade_disponivel == 3
    assert item.quantidade_reservada == 2


async def test_reserva_sem_saldo_pelo_contrato(session, stub, item_factory):
    item = await item_factory(quantidade=1)

    resposta = await stub.CheckAndReserve(
        estoque_pb2.ReservaRequest(
            item_id=str(item.id),
            quantidade=3,
            pedido_id=str(uuid.uuid4()),
            request_uuid=str(uuid.uuid4()),
        )
    )

    assert resposta.sucesso is False
    assert resposta.status == "ESTOQUE_INSUFICIENTE"


async def test_item_inexistente_retorna_not_found(stub):
    with pytest.raises(grpc.aio.AioRpcError) as erro:
        await stub.CheckAndReserve(
            estoque_pb2.ReservaRequest(
                item_id=str(uuid.uuid4()),
                quantidade=1,
                pedido_id=str(uuid.uuid4()),
                request_uuid=str(uuid.uuid4()),
            )
        )
    assert erro.value.code() is grpc.StatusCode.NOT_FOUND


async def test_quantidade_invalida_retorna_invalid_argument(stub):
    with pytest.raises(grpc.aio.AioRpcError) as erro:
        await stub.CheckAndReserve(
            estoque_pb2.ReservaRequest(
                item_id=str(uuid.uuid4()),
                quantidade=0,
                pedido_id=str(uuid.uuid4()),
                request_uuid=str(uuid.uuid4()),
            )
        )
    assert erro.value.code() is grpc.StatusCode.INVALID_ARGUMENT


async def test_pedido_id_invalido_retorna_invalid_argument(stub):
    with pytest.raises(grpc.aio.AioRpcError) as erro:
        await stub.CheckAndReserve(
            estoque_pb2.ReservaRequest(
                item_id=str(uuid.uuid4()),
                quantidade=1,
                pedido_id="nao-e-uuid",
                request_uuid=str(uuid.uuid4()),
            )
        )
    assert erro.value.code() is grpc.StatusCode.INVALID_ARGUMENT


async def test_quantidade_negativa_retorna_invalid_argument(stub):
    """Quantidade negativa nunca chega ao banco (aumentaria o saldo)."""
    with pytest.raises(grpc.aio.AioRpcError) as erro:
        await stub.CheckAndReserve(
            estoque_pb2.ReservaRequest(
                item_id=str(uuid.uuid4()),
                quantidade=-3,
                pedido_id=str(uuid.uuid4()),
                request_uuid=str(uuid.uuid4()),
            )
        )
    assert erro.value.code() is grpc.StatusCode.INVALID_ARGUMENT


async def test_consultar_item_pelo_contrato(stub, item_factory):
    item = await item_factory(quantidade=9, nome="Água")

    resposta = await stub.ConsultarItem(estoque_pb2.ItemRequest(item_id=str(item.id)))

    assert resposta.item_id == str(item.id)
    assert resposta.nome == "Água"
    assert resposta.quantidade_disponivel == 9
    assert resposta.quantidade_reservada == 0


async def test_consultar_item_inexistente_retorna_not_found(stub):
    with pytest.raises(grpc.aio.AioRpcError) as erro:
        await stub.ConsultarItem(estoque_pb2.ItemRequest(item_id=str(uuid.uuid4())))
    assert erro.value.code() is grpc.StatusCode.NOT_FOUND


async def test_release_reserva_pelo_contrato(session, stub, item_factory):
    item = await item_factory(quantidade=4)
    pedido_id = uuid.uuid4()

    await stub.CheckAndReserve(
        estoque_pb2.ReservaRequest(
            item_id=str(item.id),
            quantidade=4,
            pedido_id=str(pedido_id),
            request_uuid=str(uuid.uuid4()),
        )
    )
    resposta = await stub.ReleaseReserva(
        estoque_pb2.ReleaseRequest(
            item_id=str(item.id), quantidade=4, pedido_id=str(pedido_id)
        )
    )

    assert resposta.sucesso is True
    await session.refresh(item)
    assert item.quantidade_disponivel == 4
    assert item.quantidade_reservada == 0


async def test_release_sem_reserva_retorna_sucesso_falso(stub, item_factory):
    item = await item_factory(quantidade=4)

    resposta = await stub.ReleaseReserva(
        estoque_pb2.ReleaseRequest(
            item_id=str(item.id), quantidade=4, pedido_id=str(uuid.uuid4())
        )
    )

    assert resposta.sucesso is False
    assert "reserva" in resposta.mensagem.lower()


async def test_dois_itens_do_mesmo_pedido_pelo_contrato(session, stub, item_factory):
    """Cenário do review: o servico-pedidos chama CheckAndReserve por item com o
    mesmo `pedido_id` e depois libera cada item no cancelamento."""
    item_a = await item_factory(quantidade=4, nome="Coxinha")
    item_b = await item_factory(quantidade=4, nome="Pastel")
    pedido_id = str(uuid.uuid4())

    resposta_a = await stub.CheckAndReserve(
        estoque_pb2.ReservaRequest(
            item_id=str(item_a.id),
            quantidade=1,
            pedido_id=pedido_id,
            request_uuid=str(uuid.uuid4()),
        )
    )
    resposta_b = await stub.CheckAndReserve(
        estoque_pb2.ReservaRequest(
            item_id=str(item_b.id),
            quantidade=2,
            pedido_id=pedido_id,
            request_uuid=str(uuid.uuid4()),
        )
    )

    assert (resposta_a.sucesso, resposta_a.status) == (True, "CONFIRMADO")
    assert (resposta_b.sucesso, resposta_b.status) == (True, "CONFIRMADO")

    liberacao_a = await stub.ReleaseReserva(
        estoque_pb2.ReleaseRequest(item_id=str(item_a.id), quantidade=1, pedido_id=pedido_id)
    )
    liberacao_b = await stub.ReleaseReserva(
        estoque_pb2.ReleaseRequest(item_id=str(item_b.id), quantidade=2, pedido_id=pedido_id)
    )

    assert liberacao_a.sucesso is True
    assert liberacao_b.sucesso is True

    await session.refresh(item_a)
    await session.refresh(item_b)
    assert (item_a.quantidade_disponivel, item_a.quantidade_reservada) == (4, 0)
    assert (item_b.quantidade_disponivel, item_b.quantidade_reservada) == (4, 0)


async def test_reestocar_grpc_desabilitado_por_padrao(stub, monkeypatch: pytest.MonkeyPatch):
    """Com PERMITIR_REESTOQUE_DEMO=false, o RPC Reestocar recusa sem tocar no banco."""
    monkeypatch.setattr(settings, "permitir_reestoque_demo", False)
    resposta = await stub.Reestocar(
        estoque_pb2.ReestocarRequest(request_uuid=str(uuid.uuid4()))
    )
    assert resposta.sucesso is False
    assert resposta.status == "DESABILITADO"
    assert resposta.itens_restaurados == 0


async def test_reestocar_grpc_restaura_saldos_limpa_cotas_e_respeita_lock(
    session,
    stub,
    lock_manager,
    monkeypatch: pytest.MonkeyPatch,
):
    """RPC Reestocar restaura os 6 itens, limpa cotas_terminais e respeita lock distribuído ativo."""
    monkeypatch.setattr(settings, "permitir_reestoque_demo", True)
    coxinha = ITENS_SEED_DEMO[0]

    session.add(
        Item(
            id=coxinha["id"],
            barraca_id=coxinha["barraca_id"],
            nome=coxinha["nome"],
            descricao=coxinha["descricao"],
            preco=coxinha["preco"],
            quantidade_disponivel=2,
            quantidade_reservada=3,
        )
    )
    session.add(
        CotaTerminal(
            barraca_id=coxinha["barraca_id"],
            item_id=coxinha["id"],
            terminal_id=uuid.uuid4(),
            quantidade_alocada=3,
            expira_em=datetime.now(timezone.utc) + timedelta(hours=1),
        )
    )
    await session.commit()

    # 1. Com lock ativo em um dos itens de demo, retorna ESTOQUE_BLOQUEADO
    dono_externo = uuid.uuid4()
    assert await lock_manager.adquirir(
        coxinha["id"], dono_externo, barraca_id=coxinha["barraca_id"]
    )
    bloqueado = await stub.Reestocar(
        estoque_pb2.ReestocarRequest(request_uuid=str(uuid.uuid4()))
    )
    assert bloqueado.sucesso is False
    assert bloqueado.status == "ESTOQUE_BLOQUEADO"
    await lock_manager.liberar(coxinha["id"], dono_externo, barraca_id=coxinha["barraca_id"])

    # 2. Com lock livre, restaura os 6 itens e remove as cotas ativas
    confirmado = await stub.Reestocar(
        estoque_pb2.ReestocarRequest(request_uuid=str(uuid.uuid4()))
    )
    assert confirmado.sucesso is True
    assert confirmado.status == "CONFIRMADO"
    assert confirmado.itens_restaurados == len(ITENS_SEED_DEMO)

    session.expire_all()
    for esperado in ITENS_SEED_DEMO:
        item_db = await session.get(Item, esperado["id"])
        assert item_db is not None
        assert item_db.quantidade_disponivel == esperado["quantidade_disponivel"]
        assert item_db.quantidade_reservada == 0

    total_cotas = await session.scalar(select(func.count()).select_from(CotaTerminal))
    assert total_cotas == 0
