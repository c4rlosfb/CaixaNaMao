"""Multi-tenancy por barraca + tabela `cotas_terminais` (issue #50 / ADR-008, ADR-009).

- `itens.barraca_id` e `movimentacoes.barraca_id` (UUID NOT NULL), com backfill
  dos registros legados para a barraca default e índice composto
  `idx_itens_barraca_id (barraca_id, id)`;
- garantia de idempotência `UNIQUE (pedido_id, item_id, tipo)` em `movimentacoes`
  (defensiva: cria só se a base legada não tiver a constraint);
- `cotas_terminais` (escrow por terminal) com CHECK de saldo não negativo,
  UNIQUE para UPSERT e índices de busca por (barraca, terminal) e expiração.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-04
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Barraca default legada (mesma constante de app/tenancy.py). Migrations não
# importam código de aplicação: o valor fica congelado aqui de propósito.
_BARRACA_PADRAO = "aaaaaaaa-1111-1111-1111-111111111111"


def upgrade() -> None:
    # ------------------------------------------------------------------
    # 1. itens: barraca_id + índice composto
    # ------------------------------------------------------------------
    op.add_column("itens", sa.Column("barraca_id", sa.Uuid(as_uuid=True), nullable=True))
    op.execute(
        sa.text(
            f"UPDATE itens SET barraca_id = '{_BARRACA_PADRAO}' WHERE barraca_id IS NULL"
        )
    )
    op.alter_column("itens", "barraca_id", existing_type=sa.Uuid(as_uuid=True), nullable=False)
    op.create_index("idx_itens_barraca_id", "itens", ["barraca_id", "id"])

    # Defensiva: bases recriadas por `Base.metadata.create_all` em versões
    # antigas dos modelos podem ter ficado sem os CHECKs da 0001.
    op.execute(
        sa.text(
            """
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM pg_constraint
                     WHERE conname = 'ck_itens_disponivel_nao_negativo'
                       AND conrelid = 'itens'::regclass
                ) THEN
                    ALTER TABLE itens
                        ADD CONSTRAINT ck_itens_disponivel_nao_negativo
                        CHECK (quantidade_disponivel >= 0);
                END IF;

                IF NOT EXISTS (
                    SELECT 1 FROM pg_constraint
                     WHERE conname = 'ck_itens_reservada_nao_negativa'
                       AND conrelid = 'itens'::regclass
                ) THEN
                    ALTER TABLE itens
                        ADD CONSTRAINT ck_itens_reservada_nao_negativa
                        CHECK (quantidade_reservada >= 0);
                END IF;
            END
            $$;
            """
        )
    )

    # ------------------------------------------------------------------
    # 2. movimentacoes: barraca_id (preenchido a partir do item) + índice
    # ------------------------------------------------------------------
    op.add_column(
        "movimentacoes", sa.Column("barraca_id", sa.Uuid(as_uuid=True), nullable=True)
    )
    op.execute(
        sa.text(
            """
            UPDATE movimentacoes AS m
               SET barraca_id = i.barraca_id
              FROM itens AS i
             WHERE m.item_id = i.id
               AND m.barraca_id IS NULL
            """
        )
    )
    op.execute(
        sa.text(
            f"UPDATE movimentacoes SET barraca_id = '{_BARRACA_PADRAO}' "
            "WHERE barraca_id IS NULL"
        )
    )
    op.alter_column(
        "movimentacoes", "barraca_id", existing_type=sa.Uuid(as_uuid=True), nullable=False
    )
    op.create_index("ix_movimentacoes_barraca_id", "movimentacoes", ["barraca_id"])

    # ------------------------------------------------------------------
    # 3. Backstop de idempotência do ledger (bases legadas sem a constraint)
    # ------------------------------------------------------------------
    op.execute(
        sa.text(
            """
            DO $$
            BEGIN
                IF NOT EXISTS (
                    SELECT 1
                      FROM pg_constraint
                     WHERE conname = 'uq_movimentacoes_pedido_item_tipo'
                       AND conrelid = 'movimentacoes'::regclass
                ) THEN
                    ALTER TABLE movimentacoes
                        ADD CONSTRAINT uq_movimentacoes_pedido_item_tipo
                        UNIQUE (pedido_id, item_id, tipo);
                END IF;
            END
            $$;
            """
        )
    )

    # ------------------------------------------------------------------
    # 4. cotas_terminais (escrow local por dispositivo)
    # ------------------------------------------------------------------
    op.create_table(
        "cotas_terminais",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("barraca_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column(
            "item_id",
            sa.Uuid(as_uuid=True),
            sa.ForeignKey("itens.id"),
            nullable=False,
        ),
        sa.Column("terminal_id", sa.Uuid(as_uuid=True), nullable=False),
        sa.Column("quantidade_alocada", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("expira_em", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column(
            "atualizado_em",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("NOW()"),
        ),
        sa.CheckConstraint(
            "quantidade_alocada >= 0",
            name="ck_cotas_terminais_quantidade_nao_negativa",
        ),
        sa.UniqueConstraint(
            "barraca_id",
            "item_id",
            "terminal_id",
            name="uq_cotas_terminais_barraca_item_terminal",
        ),
    )
    op.create_index(
        "ix_cotas_terminais_barraca_terminal",
        "cotas_terminais",
        ["barraca_id", "terminal_id"],
    )
    op.create_index("ix_cotas_terminais_expira_em", "cotas_terminais", ["expira_em"])


def downgrade() -> None:
    op.drop_index("ix_cotas_terminais_expira_em", table_name="cotas_terminais")
    op.drop_index("ix_cotas_terminais_barraca_terminal", table_name="cotas_terminais")
    op.drop_table("cotas_terminais")

    op.drop_index("ix_movimentacoes_barraca_id", table_name="movimentacoes")
    op.drop_column("movimentacoes", "barraca_id")

    op.drop_index("idx_itens_barraca_id", table_name="itens")
    op.drop_column("itens", "barraca_id")
