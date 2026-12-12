"""Modelos ORM do servico-autenticacao (ADR-008)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    JSON,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    String,
    event,
)
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base
from app.utils import utcnow


class Loja(Base):
    """Nível intermediário da hierarquia v2 (ADMIN → LOJA → BARRACA).

    A loja agrupa barracas e operadores: um usuário `LOJA` só enxerga as
    barracas e a auditoria da própria loja (issue #90).
    """

    __tablename__ = "lojas"
    __table_args__ = (Index("ux_lojas_slug", "slug", unique=True),)

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    nome: Mapped[str] = mapped_column(String(120), nullable=False)
    # `unique` fica no índice nomeado acima para não emitir dois CREATE INDEX.
    slug: Mapped[str] = mapped_column(String(80), nullable=False)
    ativa: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    criado_em: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    barracas: Mapped[list["Barraca"]] = relationship("Barraca", back_populates="loja")
    usuarios: Mapped[list["Usuario"]] = relationship("Usuario", back_populates="loja")


class Barraca(Base):
    """Tenant do sistema: cada barraca tem um login compartilhado e seu estoque."""

    __tablename__ = "barracas"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    loja_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("lojas.id", ondelete="RESTRICT"),
        nullable=False,
        index=True,
    )
    nome: Mapped[str] = mapped_column(String(120), nullable=False)
    ativa: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    criado_em: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    loja: Mapped[Loja] = relationship("Loja", back_populates="barracas")
    usuarios: Mapped[list["Usuario"]] = relationship("Usuario", back_populates="barraca")


class Usuario(Base):
    """Credencial de acesso: uma por barraca (`BARRACA`) e a conta mestre (`ADMIN`)."""

    __tablename__ = "usuarios"
    __table_args__ = (
        CheckConstraint("role IN ('ADMIN', 'LOJA', 'BARRACA')", name="ck_usuarios_role"),
        CheckConstraint(
            "oauth_provider IN ('google', 'github', 'local')",
            name="ck_usuarios_oauth_provider",
        ),
        CheckConstraint(
            "(role = 'BARRACA' AND barraca_id IS NOT NULL) "
            "OR (role = 'ADMIN' AND barraca_id IS NULL) "
            "OR (role = 'LOJA' AND loja_id IS NOT NULL AND barraca_id IS NULL)",
            name="ck_usuarios_barraca_por_role",
        ),
        Index(
            "ux_usuarios_oauth_provider_sub",
            "oauth_provider",
            "oauth_sub",
            unique=True,
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    nome: Mapped[str] = mapped_column(String(120), nullable=False)
    login: Mapped[str] = mapped_column(String(80), nullable=False, unique=True, index=True)
    senha_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    role: Mapped[str] = mapped_column(String(10), nullable=False)
    barraca_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("barracas.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    # Operador `LOJA` (hierarquia v2): enxerga apenas a própria loja.
    loja_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("lojas.id", ondelete="RESTRICT"),
        nullable=True,
        index=True,
    )
    # Identidade OAuth: `local` para as credenciais de seed/demonstração.
    # `oauth_sub` é nulo em contas locais; o índice único composto permite
    # vários NULLs (comportamento de PostgreSQL e SQLite).
    oauth_provider: Mapped[str] = mapped_column(
        String(20), nullable=False, default="local", server_default="local"
    )
    oauth_sub: Mapped[str | None] = mapped_column(String(255), nullable=True)
    email: Mapped[str | None] = mapped_column(String(320), nullable=True, index=True)
    avatar_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    ativo: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    criado_em: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    barraca: Mapped[Barraca | None] = relationship("Barraca", back_populates="usuarios")
    loja: Mapped[Loja | None] = relationship("Loja", back_populates="usuarios")


class RefreshToken(Base):
    """Refresh token opaco: guardamos apenas o SHA-256 (nunca o valor em claro)."""

    __tablename__ = "refresh_tokens"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    usuario_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("usuarios.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    token_hash: Mapped[str] = mapped_column(String(64), nullable=False, unique=True, index=True)
    expira_em: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    revogado: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)


class OAuthState(Base):
    """Estado anti-CSRF de uma tentativa OAuth, com TTL curto.

    O `state` é a própria chave: o callback consome o registro atomicamente
    (delete + commit) para que o mesmo state não seja aceito duas vezes. O
    `code_challenge` fica no servidor para validar o `code_verifier` no
    callback, mesmo que o cliente seja reiniciado no meio do fluxo.
    """

    __tablename__ = "oauth_states"
    __table_args__ = (
        CheckConstraint(
            "provider IN ('google', 'github')",
            name="ck_oauth_states_provider",
        ),
    )

    state: Mapped[str] = mapped_column(String(128), primary_key=True)
    provider: Mapped[str] = mapped_column(String(20), nullable=False)
    code_challenge: Mapped[str] = mapped_column(String(128), nullable=False)
    code_challenge_method: Mapped[str] = mapped_column(
        String(10), nullable=False, default="S256", server_default="S256"
    )
    redirect_uri: Mapped[str] = mapped_column(String(500), nullable=False)
    criado_em: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )
    expira_em: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)


class AuditLog(Base):
    """Trilha append-only de ações (ADR-011 / issue #62).

    Não há endpoints de update/delete, e os listeners abaixo bloqueiam mutações
    feitas pela ORM. A migration 0002 também instala um trigger no PostgreSQL
    para impedir UPDATE/DELETE fora da aplicação.
    """

    __tablename__ = "audit_logs"
    __table_args__ = (
        CheckConstraint(
            "servico_origem IN ('servico-autenticacao', 'servico-pedidos', 'servico-estoque')",
            name="ck_audit_logs_servico_origem",
        ),
        CheckConstraint(
            "oauth_provider IS NULL OR oauth_provider IN ('google', 'github', 'local')",
            name="ck_audit_logs_oauth_provider",
        ),
        CheckConstraint(
            "role IS NULL OR role IN ('ADMIN', 'LOJA', 'BARRACA')",
            name="ck_audit_logs_role",
        ),
        Index("ix_audit_logs_barraca_criado", "barraca_id", "criado_em"),
        Index("ix_audit_logs_loja_criado", "loja_id", "criado_em"),
        Index("ix_audit_logs_usuario_criado", "usuario_id", "criado_em"),
        Index("ix_audit_logs_acao", "acao"),
        Index("ix_audit_logs_correlation_id", "correlation_id"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    # SET NULL preserva a trilha mesmo se a conta for removida; a autoria
    # (actor_email/actor_nome) continua gravada no evento.
    usuario_id: Mapped[uuid.UUID | None] = mapped_column(
        UUID(as_uuid=True),
        ForeignKey("usuarios.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    actor_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    actor_nome: Mapped[str | None] = mapped_column(String(120), nullable=True)
    oauth_provider: Mapped[str | None] = mapped_column(String(20), nullable=True)
    role: Mapped[str | None] = mapped_column(String(10), nullable=True)
    barraca_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, index=True)
    # Dimensão de loja na trilha (hierarquia v2): nula em eventos v1.
    loja_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True, index=True)
    terminal_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    servico_origem: Mapped[str] = mapped_column(String(30), nullable=False)
    acao: Mapped[str] = mapped_column(String(60), nullable=False)
    recurso_tipo: Mapped[str | None] = mapped_column(String(40), nullable=True)
    recurso_id: Mapped[str | None] = mapped_column(String(120), nullable=True)
    detalhes: Mapped[dict[str, Any]] = mapped_column(
        JSON().with_variant(JSONB, "postgresql"), nullable=False, default=dict
    )
    correlation_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    request_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    ip_origem: Mapped[str | None] = mapped_column(String(45), nullable=True)
    sucesso: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    criado_em: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, index=True
    )

    @property
    def status(self) -> str:
        """Compatibilidade de apresentação: `OK`/`FALHA` derivado de `sucesso`."""
        return "OK" if self.sucesso else "FALHA"

    @property
    def recurso(self) -> str | None:
        """Recurso legível (`tipo: id`) para clientes que exibem uma linha só."""
        if self.recurso_tipo and self.recurso_id:
            return f"{self.recurso_tipo}:{self.recurso_id}"
        return self.recurso_tipo

    @property
    def auth_method(self) -> str:
        """Método de autenticação derivado do provedor (para o painel do PWA)."""
        return "oauth2" if self.oauth_provider in {"google", "github"} else "password"


def _proibir_mutacao_auditoria(*_args: Any, **_kwargs: Any) -> None:
    raise ValueError("audit_logs é append-only: UPDATE/DELETE não são permitidos")


event.listen(AuditLog, "before_update", _proibir_mutacao_auditoria)
event.listen(AuditLog, "before_delete", _proibir_mutacao_auditoria)
