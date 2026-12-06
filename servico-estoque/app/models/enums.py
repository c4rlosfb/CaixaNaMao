"""Enumerações de domínio do servico-estoque."""

from __future__ import annotations

from enum import Enum


class TipoMovimentacao(str, Enum):
    """Tipos de movimentação registrados no ledger (`movimentacoes.tipo`).

    O ledger é a fonte de verdade da idempotência: a restrição única
    `(pedido_id, item_id, tipo)` garante que um mesmo pedido/requisição não
    reserve, libere nem consuma cota duas vezes.
    """

    RESERVA = "RESERVA"
    LIBERACAO = "LIBERACAO"
    ALOCACAO_COTA = "ALOCACAO_COTA"
    CONSUMO_COTA = "CONSUMO_COTA"
    DEVOLUCAO_COTA = "DEVOLUCAO_COTA"
    REVOGACAO_ADMIN = "REVOGACAO_ADMIN"
