"""Modelos ORM do servico-autenticacao (ADR-008)."""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, String
from sqlalchemy.dialects.postgresql import UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base
from app.utils import utcnow


class Barraca(Base):
    """Tenant do sistema: cada barraca tem um login compartilhado e seu estoque."""

    __tablename__ = "barracas"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    nome: Mapped[str] = mapped_column(String(120), nullable=False)
    ativa: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    criado_em: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    usuarios: Mapped[list["Usuario"]] = relationship("Usuario", back_populates="barraca")


class Usuario(Base):
    """Credencial de acesso: uma por barraca (`BARRACA`) e a conta mestre (`ADMIN`)."""

    __tablename__ = "usuarios"
    __table_args__ = (
        CheckConstraint("role IN ('ADMIN', 'BARRACA')", name="ck_usuarios_role"),
        CheckConstraint(
            "(role = 'BARRACA' AND barraca_id IS NOT NULL) "
            "OR (role = 'ADMIN' AND barraca_id IS NULL)",
            name="ck_usuarios_barraca_por_role",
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
    ativo: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True)
    criado_em: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow
    )

    barraca: Mapped[Barraca | None] = relationship("Barraca", back_populates="usuarios")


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
