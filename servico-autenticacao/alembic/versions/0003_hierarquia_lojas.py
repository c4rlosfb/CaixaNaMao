"""Hierarquia em 3 níveis: lojas, barracas.loja_id e RBAC LOJA (issue #90).

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-12

A migration é retrocompatível com a v1: cria a loja padrão, faz o backfill de
todas as barracas existentes e só então aplica NOT NULL. Usuários `LOJA`
só podem existir a partir desta revisão; o downgrade remove essas credenciais
(o modelo de 2 papéis não tem para onde mapeá-las) e restaura os CHECKs da v1.
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# UUID fixo espelhado em `app/tenancy.py` (LOJA_PADRAO_ID) e no seed.
LOJA_PADRAO_ID = "cccccccc-3333-3333-3333-333333333333"

CK_USUARIOS_ROLE_V1 = "role IN ('ADMIN', 'BARRACA')"
CK_USUARIOS_ROLE_V2 = "role IN ('ADMIN', 'LOJA', 'BARRACA')"
CK_USUARIOS_TENANT_V1 = (
    "(role = 'BARRACA' AND barraca_id IS NOT NULL) "
    "OR (role = 'ADMIN' AND barraca_id IS NULL)"
)
CK_USUARIOS_TENANT_V2 = (
    "(role = 'BARRACA' AND barraca_id IS NOT NULL) "
    "OR (role = 'ADMIN' AND barraca_id IS NULL) "
    "OR (role = 'LOJA' AND loja_id IS NOT NULL AND barraca_id IS NULL)"
)
CK_AUDIT_ROLE_V1 = "role IS NULL OR role IN ('ADMIN', 'BARRACA')"
CK_AUDIT_ROLE_V2 = "role IS NULL OR role IN ('ADMIN', 'LOJA', 'BARRACA')"


def _criar_trigger_auditoria() -> None:
    """Recria o trigger append-only criado pela 0002 (o downgrade o remove)."""
    op.execute(
        sa.text(
            """
            CREATE OR REPLACE FUNCTION audit_logs_append_only()
            RETURNS trigger
            LANGUAGE plpgsql
            AS $$
            BEGIN
                RAISE EXCEPTION 'audit_logs é append-only (UPDATE/DELETE bloqueado)';
            END;
            $$;
            """
        )
    )
    op.execute(
        sa.text(
            """
            CREATE TRIGGER trg_audit_logs_append_only
            BEFORE UPDATE OR DELETE ON audit_logs
            FOR EACH ROW EXECUTE FUNCTION audit_logs_append_only();
            """
        )
    )


def upgrade() -> None:
    # ------------------------------------------------------------------
    # Lojas: nível intermediário entre ADMIN e BARRACA
    # ------------------------------------------------------------------
    op.create_table(
        "lojas",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("nome", sa.String(120), nullable=False),
        sa.Column("slug", sa.String(80), nullable=False),
        sa.Column("ativa", sa.Boolean, nullable=False, server_default=sa.text("true")),
        sa.Column(
            "criado_em",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("NOW()"),
        ),
    )
    op.create_index("ux_lojas_slug", "lojas", ["slug"], unique=True)

    # Loja padrão que herda todos os tenants da v1.
    # CAST explícito: um bind textual chega como VARCHAR e o PostgreSQL recusa
    # inserir VARCHAR numa coluna UUID.
    op.execute(
        sa.text(
            "INSERT INTO lojas (id, nome, slug, ativa, criado_em) "
            "VALUES (CAST(:id AS uuid), :nome, :slug, true, NOW())"
        ).bindparams(
            id=LOJA_PADRAO_ID,
            nome="CaixaNaMão Demo",
            slug="caixanamao-demo",
        )
    )

    # ------------------------------------------------------------------
    # barracas.loja_id: anulável -> backfill -> NOT NULL + FK
    # ------------------------------------------------------------------
    op.add_column(
        "barracas",
        sa.Column("loja_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.execute(
        sa.text(
            "UPDATE barracas SET loja_id = CAST(:loja AS uuid) WHERE loja_id IS NULL"
        ).bindparams(loja=LOJA_PADRAO_ID)
    )
    op.alter_column("barracas", "loja_id", nullable=False)
    op.create_foreign_key(
        "fk_barracas_loja_id",
        "barracas",
        "lojas",
        ["loja_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_index("ix_barracas_loja_id", "barracas", ["loja_id"])

    # ------------------------------------------------------------------
    # usuarios.loja_id + CHECKs com o papel LOJA
    # ------------------------------------------------------------------
    op.add_column(
        "usuarios",
        sa.Column("loja_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_foreign_key(
        "fk_usuarios_loja_id",
        "usuarios",
        "lojas",
        ["loja_id"],
        ["id"],
        ondelete="RESTRICT",
    )
    op.create_index("ix_usuarios_loja_id", "usuarios", ["loja_id"])

    op.drop_constraint("ck_usuarios_role", "usuarios", type_="check")
    op.create_check_constraint("ck_usuarios_role", "usuarios", CK_USUARIOS_ROLE_V2)
    op.drop_constraint("ck_usuarios_barraca_por_role", "usuarios", type_="check")
    op.create_check_constraint(
        "ck_usuarios_barraca_por_role", "usuarios", CK_USUARIOS_TENANT_V2
    )

    # ------------------------------------------------------------------
    # audit_logs: dimensão de loja e papel LOJA
    # ------------------------------------------------------------------
    op.add_column(
        "audit_logs",
        sa.Column("loja_id", postgresql.UUID(as_uuid=True), nullable=True),
    )
    op.create_index("ix_audit_logs_loja_id", "audit_logs", ["loja_id"])
    op.create_index(
        "ix_audit_logs_loja_criado",
        "audit_logs",
        ["loja_id", sa.text("criado_em DESC")],
    )
    op.drop_constraint("ck_audit_logs_role", "audit_logs", type_="check")
    op.create_check_constraint("ck_audit_logs_role", "audit_logs", CK_AUDIT_ROLE_V2)


def downgrade() -> None:
    # O trigger append-only bloquearia a limpeza abaixo; ele é recriado no fim.
    op.execute(sa.text("DROP TRIGGER IF EXISTS trg_audit_logs_append_only ON audit_logs"))

    # Não existe papel equivalente na v1: eventos LOJA ficam sem role e as
    # credenciais LOJA (que não podem violar o CHECK restaurado) são removidas.
    op.execute(sa.text("UPDATE audit_logs SET role = NULL WHERE role = 'LOJA'"))
    op.execute(sa.text("DELETE FROM usuarios WHERE role = 'LOJA'"))

    op.drop_constraint("ck_audit_logs_role", "audit_logs", type_="check")
    op.create_check_constraint("ck_audit_logs_role", "audit_logs", CK_AUDIT_ROLE_V1)
    op.drop_index("ix_audit_logs_loja_criado", table_name="audit_logs")
    op.drop_index("ix_audit_logs_loja_id", table_name="audit_logs")
    op.drop_column("audit_logs", "loja_id")

    op.drop_constraint("ck_usuarios_barraca_por_role", "usuarios", type_="check")
    op.create_check_constraint(
        "ck_usuarios_barraca_por_role", "usuarios", CK_USUARIOS_TENANT_V1
    )
    op.drop_constraint("ck_usuarios_role", "usuarios", type_="check")
    op.create_check_constraint("ck_usuarios_role", "usuarios", CK_USUARIOS_ROLE_V1)
    op.drop_index("ix_usuarios_loja_id", table_name="usuarios")
    op.drop_constraint("fk_usuarios_loja_id", "usuarios", type_="foreignkey")
    op.drop_column("usuarios", "loja_id")

    op.drop_index("ix_barracas_loja_id", table_name="barracas")
    op.drop_constraint("fk_barracas_loja_id", "barracas", type_="foreignkey")
    op.drop_column("barracas", "loja_id")

    op.drop_index("ux_lojas_slug", table_name="lojas")
    op.drop_table("lojas")

    _criar_trigger_auditoria()
