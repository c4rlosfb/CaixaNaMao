"""OAuth 2.0/PKCE + trilha de auditoria append-only (issue #62).

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-05
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # ------------------------------------------------------------------
    # Identidade OAuth nas credenciais existentes (contas locais viram
    # oauth_provider='local'; oauth_sub fica NULL).
    # ------------------------------------------------------------------
    op.add_column("usuarios", sa.Column("oauth_provider", sa.String(20), nullable=True))
    op.add_column("usuarios", sa.Column("oauth_sub", sa.String(255), nullable=True))
    op.add_column("usuarios", sa.Column("email", sa.String(320), nullable=True))
    op.add_column("usuarios", sa.Column("avatar_url", sa.String(500), nullable=True))
    op.execute(sa.text("UPDATE usuarios SET oauth_provider = 'local' WHERE oauth_provider IS NULL"))
    op.alter_column(
        "usuarios",
        "oauth_provider",
        nullable=False,
        server_default=sa.text("'local'"),
    )
    op.create_check_constraint(
        "ck_usuarios_oauth_provider",
        "usuarios",
        "oauth_provider IN ('google', 'github', 'local')",
    )
    op.create_index(
        "ux_usuarios_oauth_provider_sub",
        "usuarios",
        ["oauth_provider", "oauth_sub"],
        unique=True,
    )
    op.create_index("ix_usuarios_email", "usuarios", ["email"])

    # ------------------------------------------------------------------
    # States OAuth de curta duração (CSRF + PKCE)
    # ------------------------------------------------------------------
    op.create_table(
        "oauth_states",
        sa.Column("state", sa.String(128), primary_key=True),
        sa.Column("provider", sa.String(20), nullable=False),
        sa.Column("code_challenge", sa.String(128), nullable=False),
        sa.Column(
            "code_challenge_method",
            sa.String(10),
            nullable=False,
            server_default=sa.text("'S256'"),
        ),
        sa.Column("redirect_uri", sa.String(500), nullable=False),
        sa.Column(
            "criado_em",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("NOW()"),
        ),
        sa.Column("expira_em", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.CheckConstraint(
            "provider IN ('google', 'github')",
            name="ck_oauth_states_provider",
        ),
    )
    op.create_index("ix_oauth_states_expira_em", "oauth_states", ["expira_em"])

    # ------------------------------------------------------------------
    # Trilha de auditoria append-only
    # ------------------------------------------------------------------
    op.create_table(
        "audit_logs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "usuario_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("usuarios.id", ondelete="SET NULL"),
            nullable=True,
        ),
        sa.Column("actor_email", sa.String(320), nullable=True),
        sa.Column("actor_nome", sa.String(120), nullable=True),
        sa.Column("oauth_provider", sa.String(20), nullable=True),
        sa.Column("role", sa.String(10), nullable=True),
        sa.Column("barraca_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("terminal_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("servico_origem", sa.String(30), nullable=False),
        sa.Column("acao", sa.String(60), nullable=False),
        sa.Column("recurso_tipo", sa.String(40), nullable=True),
        sa.Column("recurso_id", sa.String(120), nullable=True),
        sa.Column(
            "detalhes",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.Column("correlation_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("request_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("ip_origem", sa.String(45), nullable=True),
        sa.Column(
            "sucesso",
            sa.Boolean,
            nullable=False,
            server_default=sa.text("true"),
        ),
        sa.Column(
            "criado_em",
            sa.TIMESTAMP(timezone=True),
            nullable=False,
            server_default=sa.text("NOW()"),
        ),
        sa.CheckConstraint(
            "servico_origem IN ('servico-autenticacao', 'servico-pedidos', 'servico-estoque')",
            name="ck_audit_logs_servico_origem",
        ),
        sa.CheckConstraint(
            "oauth_provider IS NULL OR oauth_provider IN ('google', 'github', 'local')",
            name="ck_audit_logs_oauth_provider",
        ),
        sa.CheckConstraint(
            "role IS NULL OR role IN ('ADMIN', 'BARRACA')",
            name="ck_audit_logs_role",
        ),
    )
    op.create_index("ix_audit_logs_usuario_id", "audit_logs", ["usuario_id"])
    op.create_index("ix_audit_logs_barraca_id", "audit_logs", ["barraca_id"])
    op.create_index("ix_audit_logs_acao", "audit_logs", ["acao"])
    op.create_index("ix_audit_logs_correlation_id", "audit_logs", ["correlation_id"])
    op.create_index("ix_audit_logs_criado_em", "audit_logs", ["criado_em"])
    op.create_index(
        "ix_audit_logs_barraca_criado",
        "audit_logs",
        ["barraca_id", sa.text("criado_em DESC")],
    )
    op.create_index(
        "ix_audit_logs_usuario_criado",
        "audit_logs",
        ["usuario_id", sa.text("criado_em DESC")],
    )

    # Imutabilidade no nível do banco (a ORM também tem listeners que
    # bloqueiam UPDATE/DELETE; o trigger cobre SQL direto).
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


def downgrade() -> None:
    op.execute(sa.text("DROP TRIGGER IF EXISTS trg_audit_logs_append_only ON audit_logs"))
    op.execute(sa.text("DROP FUNCTION IF EXISTS audit_logs_append_only()"))
    op.drop_table("audit_logs")
    op.drop_index("ix_oauth_states_expira_em", table_name="oauth_states")
    op.drop_table("oauth_states")
    op.drop_index("ix_usuarios_email", table_name="usuarios")
    op.drop_index("ux_usuarios_oauth_provider_sub", table_name="usuarios")
    op.drop_constraint("ck_usuarios_oauth_provider", "usuarios", type_="check")
    op.drop_column("usuarios", "avatar_url")
    op.drop_column("usuarios", "email")
    op.drop_column("usuarios", "oauth_sub")
    op.drop_column("usuarios", "oauth_provider")
