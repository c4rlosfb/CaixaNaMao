"""Modelo da tabela `cotas_terminais` — escrow local por terminal (issue #50).

Cada linha é a cota de um item alocada a um aparelho (`terminal_id`) de uma
barraca. O saldo global da barraca (`itens.quantidade_disponivel`) é debitado no
momento da alocação; a soma das cotas dos terminais + o saldo disponível
representa o total físico da barraca.

A restrição `UNIQUE (barraca_id, item_id, terminal_id)` é o que permite o
`UPSERT` atômico de incremento/abatimento de cota por terminal (ADR-009).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import CheckConstraint, ForeignKey, Index, Integer, UniqueConstraint, Uuid, func
from sqlalchemy.orm import Mapped, mapped_column
from sqlalchemy.types import TIMESTAMP

from app.models.base import Base


class CotaTerminal(Base):
    """Cota de um item alocada a um terminal (escrow offline-first)."""

    __tablename__ = "cotas_terminais"
    __table_args__ = (
        CheckConstraint(
            "quantidade_alocada >= 0", name="ck_cotas_terminais_quantidade_nao_negativa"
        ),
        UniqueConstraint(
            "barraca_id",
            "item_id",
            "terminal_id",
            name="uq_cotas_terminais_barraca_item_terminal",
        ),
        Index("ix_cotas_terminais_barraca_terminal", "barraca_id", "terminal_id"),
        Index("ix_cotas_terminais_expira_em", "expira_em"),
    )

    id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), primary_key=True, default=uuid.uuid4)
    barraca_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    item_id: Mapped[uuid.UUID] = mapped_column(
        Uuid(as_uuid=True),
        ForeignKey("itens.id"),
        nullable=False,
    )
    terminal_id: Mapped[uuid.UUID] = mapped_column(Uuid(as_uuid=True), nullable=False)
    quantidade_alocada: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    expira_em: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    atualizado_em: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now(),
    )

    def __repr__(self) -> str:  # pragma: no cover - depuração
        return (
            f"CotaTerminal(barraca_id={self.barraca_id!s}, item_id={self.item_id!s}, "
            f"terminal_id={self.terminal_id!s}, quantidade={self.quantidade_alocada})"
        )
