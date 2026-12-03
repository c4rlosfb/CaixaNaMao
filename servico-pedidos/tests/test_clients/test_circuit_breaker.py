"""Testes do Circuit Breaker do caminho Pedidos → Estoque (issue #16).

Máquina de estados isolada: sem gRPC, sem rede e com relógio injetado, para que
`ABERTO -> MEIO_ABERTO` seja testado sem `sleep`.
"""

from __future__ import annotations

from app.clients.circuit_breaker import CircuitBreaker, EstadoCircuito


def _breaker(falhas_limite: int = 3, reset_segundos: float = 10.0, agora: list[float] | None = None):
    relogio = agora if agora is not None else [0.0]
    return CircuitBreaker(
        "teste",
        falhas_limite=falhas_limite,
        reset_segundos=reset_segundos,
        clock=lambda: relogio[0],
    ), relogio


def test_comeca_fechado_e_permite_chamadas() -> None:
    breaker, _ = _breaker()

    assert breaker.estado is EstadoCircuito.FECHADO
    assert breaker.permite_chamada() is True


def test_abre_somente_ao_atingir_o_limite_de_falhas() -> None:
    breaker, _ = _breaker(falhas_limite=3)

    breaker.registrar_falha()
    breaker.registrar_falha()
    assert breaker.estado is EstadoCircuito.FECHADO
    assert breaker.permite_chamada() is True

    breaker.registrar_falha()
    assert breaker.estado is EstadoCircuito.ABERTO
    assert breaker.permite_chamada() is False


def test_sucesso_zera_as_falhas_consecutivas() -> None:
    breaker, _ = _breaker(falhas_limite=3)

    breaker.registrar_falha()
    breaker.registrar_falha()
    breaker.registrar_sucesso()

    assert breaker.falhas_consecutivas == 0
    breaker.registrar_falha()
    breaker.registrar_falha()
    assert breaker.estado is EstadoCircuito.FECHADO, "sucesso no meio do caminho reinicia a contagem"


def test_meio_aberto_libera_sondagem_apos_reset() -> None:
    breaker, agora = _breaker(falhas_limite=1, reset_segundos=10.0)
    breaker.registrar_falha()
    assert breaker.estado is EstadoCircuito.ABERTO

    agora[0] = 9.9
    assert breaker.permite_chamada() is False

    agora[0] = 10.0
    assert breaker.estado is EstadoCircuito.MEIO_ABERTO
    assert breaker.permite_chamada() is True


def test_sucesso_na_sondagem_fecha_o_circuito() -> None:
    breaker, agora = _breaker(falhas_limite=1, reset_segundos=10.0)
    breaker.registrar_falha()
    agora[0] = 10.0
    assert breaker.estado is EstadoCircuito.MEIO_ABERTO

    breaker.registrar_sucesso()
    assert breaker.estado is EstadoCircuito.FECHADO
    assert breaker.falhas_consecutivas == 0


def test_falha_na_sondagem_reabre_e_reinicia_a_janela() -> None:
    breaker, agora = _breaker(falhas_limite=1, reset_segundos=10.0)
    breaker.registrar_falha()
    agora[0] = 10.0
    assert breaker.estado is EstadoCircuito.MEIO_ABERTO

    breaker.registrar_falha()
    assert breaker.estado is EstadoCircuito.ABERTO

    # A janela recomeça na falha da sondagem, não na abertura original.
    agora[0] = 15.0
    assert breaker.permite_chamada() is False
    agora[0] = 20.0
    assert breaker.permite_chamada() is True


def test_meio_aberto_libera_apenas_uma_sonda_concorrente() -> None:
    breaker, agora = _breaker(falhas_limite=1, reset_segundos=10.0)
    breaker.registrar_falha()
    agora[0] = 10.0

    resultados = [breaker.permite_chamada() for _ in range(5)]

    assert resultados == [True, False, False, False, False]
    assert breaker.estado is EstadoCircuito.MEIO_ABERTO

    # Após sucesso da sonda, o circuito fecha e volta a liberar chamadas normalmente.
    breaker.registrar_sucesso()
    assert breaker.estado is EstadoCircuito.FECHADO
    assert breaker.permite_chamada() is True


def test_reset_segundos_minimo_nao_desliga_o_circuito() -> None:
    breaker, agora = _breaker(falhas_limite=1, reset_segundos=0.0)
    assert breaker.reset_segundos == 1.0

    breaker.registrar_falha()
    assert breaker.estado is EstadoCircuito.ABERTO
    assert breaker.permite_chamada() is False

    agora[0] = 0.9
    assert breaker.permite_chamada() is False
    agora[0] = 1.0
    assert breaker.permite_chamada() is True
