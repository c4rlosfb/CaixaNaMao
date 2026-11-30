"""Circuit Breaker do caminho crítico Pedidos → Estoque (issue #16).

Estados: **FECHADO** → **ABERTO** depois de `falhas_limite` falhas de transporte
consecutivas; **ABERTO** rejeita chamadas sem tocar a rede por `reset_segundos` e
então entra em **MEIO_ABERTO**, uma janela de sondagem em que as chamadas voltam a
passar: sucesso fecha o circuito, falha reabre e reinicia a janela.

Só falha de **transporte** conta (`UNAVAILABLE`, `DEADLINE_EXCEEDED`). Uma resposta
de erro vinda do servidor (ex.: `NOT_FOUND`) prova que o caminho está de pé e conta
como sucesso — abrir o circuito por erro de negócio derrubaria o serviço inteiro
por causa de um item inexistente. Quem classifica o erro é o cliente gRPC.

Sem dependências e sem I/O: o relógio é injetável (`clock`) para os testes e nada
aqui faz `await`, então o estado não precisa de lock no event loop.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable
from enum import Enum

logger = logging.getLogger(__name__)


class EstadoCircuito(str, Enum):
    FECHADO = "FECHADO"
    ABERTO = "ABERTO"
    MEIO_ABERTO = "MEIO_ABERTO"


class CircuitBreaker:
    """Estado do circuito de um destino (ex.: `estoque`)."""

    def __init__(
        self,
        nome: str,
        *,
        falhas_limite: int = 5,
        reset_segundos: float = 30.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.nome = nome
        self._falhas_limite = max(1, falhas_limite)
        self._reset_segundos = max(0.0, reset_segundos)
        self._clock = clock
        self._estado = EstadoCircuito.FECHADO
        self._falhas = 0
        self._aberto_em = 0.0

    @property
    def estado(self) -> EstadoCircuito:
        self._avaliar_transicao()
        return self._estado

    @property
    def falhas_consecutivas(self) -> int:
        return self._falhas

    def permite_chamada(self) -> bool:
        """True quando a chamada pode ir para a rede (FECHADO ou MEIO_ABERTO)."""
        self._avaliar_transicao()
        return self._estado is not EstadoCircuito.ABERTO

    def registrar_sucesso(self) -> None:
        if self._estado is not EstadoCircuito.FECHADO:
            logger.info("Circuito %s fechado: destino respondeu novamente", self.nome)
        self._estado = EstadoCircuito.FECHADO
        self._falhas = 0

    def registrar_falha(self) -> None:
        if self._estado is EstadoCircuito.MEIO_ABERTO:
            self._abrir()
            return

        self._falhas += 1
        if self._falhas >= self._falhas_limite:
            self._abrir()

    def _abrir(self) -> None:
        logger.warning(
            "Circuito %s ABERTO após %d falhas consecutivas; chamadas bloqueadas por %.0fs",
            self.nome,
            self._falhas,
            self._reset_segundos,
        )
        self._estado = EstadoCircuito.ABERTO
        self._aberto_em = self._clock()

    def _avaliar_transicao(self) -> None:
        if self._estado is not EstadoCircuito.ABERTO:
            return
        if (self._clock() - self._aberto_em) >= self._reset_segundos:
            self._estado = EstadoCircuito.MEIO_ABERTO
