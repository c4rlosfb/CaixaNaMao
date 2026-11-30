"""Integração Circuit Breaker ↔ EstoqueClient (issue #16).

Sobe o cliente real (`EstoqueClient`) contra um stub falso: o objetivo é provar
que, com o circuito aberto, a chamada **não sai para a rede** e que a resposta
volta como `INDISPONIVEL` (503 rápido) em vez de esperar o deadline de 5s.
"""

from __future__ import annotations

import uuid
from unittest.mock import AsyncMock, MagicMock

import grpc
import pytest

from app.clients.circuit_breaker import CircuitBreaker, EstadoCircuito
from app.clients.estoque_client import EstoqueClient, StatusReserva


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
    monkeypatch.setattr(grpc.aio, "insecure_channel", lambda target: MagicMock())
    breaker = CircuitBreaker("estoque", falhas_limite=2, reset_segundos=60.0)
    return EstoqueClient(breaker=breaker)


@pytest.fixture
def stub(cliente: EstoqueClient) -> MagicMock:
    stub_falso = MagicMock()
    stub_falso.CheckAndReserve = AsyncMock()
    stub_falso.ReleaseReserva = AsyncMock()
    stub_falso.ConsultarItem = AsyncMock()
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


async def test_release_e_consulta_respeitam_o_circuito_aberto(
    cliente: EstoqueClient, stub: MagicMock
) -> None:
    stub.CheckAndReserve.side_effect = FakeRpcError(grpc.StatusCode.UNAVAILABLE)
    await _reservar(cliente)
    await _reservar(cliente)
    assert cliente.circuito.estado is EstadoCircuito.ABERTO

    release = await cliente.release_reserva(uuid.uuid4(), 1, uuid.uuid4())
    consulta = await cliente.consultar_item(uuid.uuid4())

    assert release.sucesso is False
    assert "circuito aberto" in release.mensagem
    assert consulta is None
    assert stub.ReleaseReserva.await_count == 0
    assert stub.ConsultarItem.await_count == 0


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
