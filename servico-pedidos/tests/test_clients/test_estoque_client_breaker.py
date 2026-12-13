"""Integração Circuit Breaker ↔ EstoqueClient (issue #16).

Sobe o cliente real (`EstoqueClient`) contra um stub falso: o objetivo é provar
que, com o circuito aberto, a chamada **não sai para a rede** e que a resposta
volta como `INDISPONIVEL` (503 rápido) em vez de esperar o deadline de 5s.
"""

from __future__ import annotations

import asyncio
import uuid
from unittest.mock import AsyncMock, MagicMock

import grpc
import pytest

from app.clients.circuit_breaker import CircuitBreaker, EstadoCircuito
from app.clients.estoque_client import EstoqueClient, StatusCota, StatusReserva


class FakeRpcError(grpc.aio.AioRpcError):
    """`AioRpcError` real é final para o mock; mesma abordagem de test_produtos.py."""

    def __init__(self, code: grpc.StatusCode, details: str = "fake error") -> None:
        super().__init__(
            code=code,
            initial_metadata=(),
            trailing_metadata=(),
            details=details,
            debug_error_string="",
        )

    def code(self) -> grpc.StatusCode:
        return self._code


@pytest.fixture
def cliente(monkeypatch) -> EstoqueClient:
    """`EstoqueClient` com canal falso e circuito de 2 falhas / 60s."""
    monkeypatch.setattr(grpc.aio, "insecure_channel", lambda target, **_kwargs: MagicMock())
    breaker = CircuitBreaker("estoque", falhas_limite=2, reset_segundos=60.0)
    return EstoqueClient(breaker=breaker)


@pytest.fixture
def stub(cliente: EstoqueClient) -> MagicMock:
    stub_falso = MagicMock()
    stub_falso.CheckAndReserve = AsyncMock()
    stub_falso.ReleaseReserva = AsyncMock()
    stub_falso.ConsultarItem = AsyncMock()
    stub_falso.AlocarCotaTerminal = AsyncMock()
    stub_falso.ConfirmarConsumoCota = AsyncMock()
    stub_falso.DevolverOuRevogarCota = AsyncMock()
    stub_falso.ListarCotasBarraca = AsyncMock()
    cliente._available = True
    cliente._stub = stub_falso
    return stub_falso


async def _reservar(cliente: EstoqueClient):
    return await cliente.check_and_reserve(
        item_id=uuid.uuid4(),
        quantidade=1,
        pedido_id=uuid.uuid4(),
        request_uuid=uuid.uuid4(),
    )


async def test_falhas_de_transporte_abrem_o_circuito_e_a_chamada_seguinte_nao_sai(
    cliente: EstoqueClient, stub: MagicMock
) -> None:
    stub.CheckAndReserve.side_effect = FakeRpcError(grpc.StatusCode.UNAVAILABLE)

    primeira = await _reservar(cliente)
    segunda = await _reservar(cliente)
    assert primeira.status is StatusReserva.ERRO
    assert segunda.status is StatusReserva.ERRO
    assert cliente.circuito.estado is EstadoCircuito.ABERTO

    terceira = await _reservar(cliente)

    assert terceira.status is StatusReserva.INDISPONIVEL
    assert stub.CheckAndReserve.await_count == 2, "com o circuito aberto a chamada não deve ir à rede"


async def test_deadline_excedido_conta_como_falha_de_transporte(
    cliente: EstoqueClient, stub: MagicMock
) -> None:
    stub.CheckAndReserve.side_effect = FakeRpcError(grpc.StatusCode.DEADLINE_EXCEEDED)

    await _reservar(cliente)
    await _reservar(cliente)

    assert cliente.circuito.estado is EstadoCircuito.ABERTO


async def test_erro_de_negocio_do_servidor_nao_abre_o_circuito(
    cliente: EstoqueClient, stub: MagicMock
) -> None:
    """NOT_FOUND é resposta do servidor: o caminho está de pé, não pode abrir o circuito."""
    item_id = uuid.uuid4()
    stub.ConsultarItem.side_effect = FakeRpcError(grpc.StatusCode.NOT_FOUND)

    for _ in range(5):
        assert await cliente.consultar_item(item_id) is None

    assert cliente.circuito.estado is EstadoCircuito.FECHADO


async def test_consulta_respeita_o_circuito_aberto(
    cliente: EstoqueClient, stub: MagicMock
) -> None:
    stub.CheckAndReserve.side_effect = FakeRpcError(grpc.StatusCode.UNAVAILABLE)
    await _reservar(cliente)
    await _reservar(cliente)
    assert cliente.circuito.estado is EstadoCircuito.ABERTO

    consulta = await cliente.consultar_item(uuid.uuid4())

    assert consulta is None
    assert stub.ConsultarItem.await_count == 0


async def test_compensacao_release_reserva_passa_mesmo_com_circuito_aberto(
    cliente: EstoqueClient, stub: MagicMock
) -> None:
    """Regressão do PR #57: reserva A OK -> N timeouts -> circuito ABERTO -> compensação chega ao stub."""
    item_a = uuid.uuid4()
    pedido_id = uuid.uuid4()

    # Item A reservado com sucesso; itens seguintes sofrem DEADLINE_EXCEEDED e abrem o circuito.
    stub.CheckAndReserve.side_effect = [
        MagicMock(sucesso=True, status=StatusReserva.CONFIRMADO.value, mensagem="OK"),
        FakeRpcError(grpc.StatusCode.DEADLINE_EXCEEDED),
        FakeRpcError(grpc.StatusCode.DEADLINE_EXCEEDED),
    ]
    stub.ReleaseReserva.return_value = MagicMock(sucesso=True, mensagem="Reserva liberada")

    res_a = await cliente.check_and_reserve(item_a, 1, pedido_id, uuid.uuid4())
    assert res_a.sucesso is True
    await _reservar(cliente)
    await _reservar(cliente)
    assert cliente.circuito.estado is EstadoCircuito.ABERTO

    # Compensação não pode ser bloqueada pelo circuito aberto, senão a reserva de A fica órfã.
    release = await cliente.release_reserva(item_a, 1, pedido_id)

    assert release.sucesso is True
    assert stub.ReleaseReserva.await_count == 1
    assert cliente.circuito.estado is EstadoCircuito.FECHADO


async def test_recuperacao_fecha_o_circuito_apos_a_sondagem(
    cliente: EstoqueClient, stub: MagicMock
) -> None:
    stub.CheckAndReserve.side_effect = FakeRpcError(grpc.StatusCode.UNAVAILABLE)
    await _reservar(cliente)
    await _reservar(cliente)
    assert cliente.circuito.estado is EstadoCircuito.ABERTO

    # O reset já venceu (o relógio do circuito é monotônico; forçamos a janela).
    cliente.circuito._aberto_em -= 61.0

    stub.CheckAndReserve.side_effect = None
    stub.CheckAndReserve.return_value = MagicMock(
        sucesso=True, status=StatusReserva.CONFIRMADO.value, mensagem="OK"
    )

    resultado = await _reservar(cliente)

    assert resultado.status is StatusReserva.CONFIRMADO
    assert cliente.circuito.estado is EstadoCircuito.FECHADO


async def test_cancelamento_na_sonda_check_and_reserve_libera_vaga(
    cliente: EstoqueClient, stub: MagicMock
) -> None:
    """Regressão do PR #57: CancelledError na sonda em MEIO_ABERTO não pode travar o circuito."""
    stub.CheckAndReserve.side_effect = FakeRpcError(grpc.StatusCode.UNAVAILABLE)
    await _reservar(cliente)
    await _reservar(cliente)
    assert cliente.circuito.estado is EstadoCircuito.ABERTO

    cliente.circuito._aberto_em -= 61.0
    assert cliente.circuito.estado is EstadoCircuito.MEIO_ABERTO

    stub.CheckAndReserve.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await _reservar(cliente)

    assert cliente.circuito.estado is EstadoCircuito.MEIO_ABERTO

    # Vaga de sondagem liberada: próxima chamada consegue sondar e fechar o circuito.
    stub.CheckAndReserve.side_effect = None
    stub.CheckAndReserve.return_value = MagicMock(
        sucesso=True, status=StatusReserva.CONFIRMADO.value, mensagem="OK"
    )
    resultado = await _reservar(cliente)
    assert resultado.status is StatusReserva.CONFIRMADO
    assert cliente.circuito.estado is EstadoCircuito.FECHADO


async def test_cancelamento_na_sonda_consultar_item_libera_vaga(
    cliente: EstoqueClient, stub: MagicMock
) -> None:
    """Regressão do PR #57: CancelledError na sonda de consultar_item também libera a vaga."""
    stub.CheckAndReserve.side_effect = FakeRpcError(grpc.StatusCode.UNAVAILABLE)
    await _reservar(cliente)
    await _reservar(cliente)
    assert cliente.circuito.estado is EstadoCircuito.ABERTO

    cliente.circuito._aberto_em -= 61.0
    assert cliente.circuito.estado is EstadoCircuito.MEIO_ABERTO

    stub.ConsultarItem.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await cliente.consultar_item(uuid.uuid4())

    assert cliente.circuito.estado is EstadoCircuito.MEIO_ABERTO
    assert cliente.circuito.permite_chamada() is True


async def test_escrow_alocar_consumir_devolver_listar_respeitam_circuito_e_cancelamento(
    cliente: EstoqueClient, stub: MagicMock
) -> None:
    """Os 4 RPCs Escrow respeitam circuito aberto e liberam vaga de sonda em CancelledError."""
    barraca_id = uuid.uuid4()
    terminal_id = uuid.uuid4()
    item_id = uuid.uuid4()

    stub.AlocarCotaTerminal.side_effect = FakeRpcError(grpc.StatusCode.UNAVAILABLE)
    r1 = await cliente.alocar_cota_terminal(barraca_id, terminal_id, [(item_id, 5)], uuid.uuid4())
    r2 = await cliente.alocar_cota_terminal(barraca_id, terminal_id, [(item_id, 5)], uuid.uuid4())
    assert r1.status is StatusCota.INDISPONIVEL
    assert r2.status is StatusCota.INDISPONIVEL
    assert cliente.circuito.estado is EstadoCircuito.ABERTO

    # Com circuito aberto, nenhum RPC Escrow vai à rede
    r_consumo = await cliente.confirmar_consumo_cota(
        barraca_id, terminal_id, [(item_id, 1)], uuid.uuid4(), uuid.uuid4()
    )
    r_devolver = await cliente.devolver_ou_revogar_cota(
        barraca_id, terminal_id, [], "DEVOLUCAO_VOLUNTARIA", uuid.uuid4()
    )
    r_listar = await cliente.listar_cotas_barraca(barraca_id, terminal_id)
    assert r_consumo.status is StatusCota.INDISPONIVEL
    assert r_devolver.status is StatusCota.INDISPONIVEL
    assert r_listar.sucesso is False and r_listar.indisponivel is True
    assert stub.ConfirmarConsumoCota.await_count == 0
    assert stub.DevolverOuRevogarCota.await_count == 0
    assert stub.ListarCotasBarraca.await_count == 0

    # Em MEIO_ABERTO, CancelledError na sonda de ConfirmarConsumoCota libera a vaga
    cliente.circuito._aberto_em -= 61.0
    assert cliente.circuito.estado is EstadoCircuito.MEIO_ABERTO
    stub.ConfirmarConsumoCota.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await cliente.confirmar_consumo_cota(
            barraca_id, terminal_id, [(item_id, 1)], uuid.uuid4(), uuid.uuid4()
        )
    assert cliente.circuito.estado is EstadoCircuito.MEIO_ABERTO
    assert cliente.circuito.permite_chamada() is True
