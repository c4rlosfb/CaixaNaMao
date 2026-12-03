"""Cria barracas, usuarios e refresh_tokens.

Revision ID: 0001
Revises:
Create Date: 2026-12-03
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import UUID

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "barracas",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("nome", sa.String(120), nullable=False),
        sa.Column("ativa", sa.Boolean, nullable=False, server_default=sa.text("true")),
        sa.Column(
            "criado_em",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("NOW()"),
        ),
    )

    op.create_table(
        "usuarios",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column("nome", sa.String(120), nullable=False),
        # O índice único de login é criado explicitamente abaixo: com
        # `unique=True` aqui o Alembic emitiria um segundo CREATE INDEX.
        sa.Column("login", sa.String(80), nullable=False),
        sa.Column("senha_hash", sa.String(255), nullable=False),
        sa.Column("role", sa.String(10), nullable=False),
        sa.Column(
            "barraca_id",
            UUID(as_uuid=True),
            sa.ForeignKey("barracas.id", ondelete="CASCADE"),
            nullable=True,
        ),
        sa.Column("ativo", sa.Boolean, nullable=False, server_default=sa.text("true")),
        sa.Column(
            "criado_em",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("NOW()"),
        ),
        sa.CheckConstraint("role IN ('ADMIN', 'BARRACA')", name="ck_usuarios_role"),
        sa.CheckConstraint(
            "(role = 'BARRACA' AND barraca_id IS NOT NULL) "
            "OR (role = 'ADMIN' AND barraca_id IS NULL)",
            name="ck_usuarios_barraca_por_role",
        ),
    )
    op.create_index("ix_usuarios_login", "usuarios", ["login"], unique=True)
    op.create_index("ix_usuarios_barraca_id", "usuarios", ["barraca_id"])

    op.create_table(
        "refresh_tokens",
        sa.Column("id", UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "usuario_id",
            UUID(as_uuid=True),
            sa.ForeignKey("usuarios.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("expira_em", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("revogado", sa.Boolean, nullable=False, server_default=sa.text("false")),
    )
    op.create_index("ix_refresh_tokens_usuario_id", "refresh_tokens", ["usuario_id"])
    op.create_index("ix_refresh_tokens_token_hash", "refresh_tokens", ["token_hash"], unique=True)


def downgrade() -> None:
    op.drop_table("refresh_tokens")
    op.drop_table("usuarios")
    op.drop_table("barracas")
