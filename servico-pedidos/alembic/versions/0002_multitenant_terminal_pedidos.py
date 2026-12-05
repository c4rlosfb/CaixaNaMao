"""Adiciona barraca_id (multi-tenancy) e terminal_id (sync offline) na tabela pedidos.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-04
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BARRACA_PADRAO_ID = uuid.UUID("aaaaaaaa-1111-1111-1111-111111111111")


def upgrade() -> None:
    op.add_column("pedidos", sa.Column("barraca_id", UUID(as_uuid=True), nullable=True))
    op.execute(
        sa.text("UPDATE pedidos SET barraca_id = :padrao WHERE barraca_id IS NULL").bindparams(
            padrao=_BARRACA_PADRAO_ID
        )
    )
    op.alter_column("pedidos", "barraca_id", nullable=False)
    op.create_index("ix_pedidos_barraca_id", "pedidos", ["barraca_id"])

    op.add_column("pedidos", sa.Column("terminal_id", UUID(as_uuid=True), nullable=True))
    op.create_index("ix_pedidos_terminal_id", "pedidos", ["terminal_id"])


def downgrade() -> None:
    op.drop_index("ix_pedidos_terminal_id", table_name="pedidos")
    op.drop_column("pedidos", "terminal_id")
    op.drop_index("ix_pedidos_barraca_id", table_name="pedidos")
    op.drop_column("pedidos", "barraca_id")
