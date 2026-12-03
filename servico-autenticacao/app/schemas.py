"""Schemas Pydantic do servico-autenticacao (contrato REST)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.security import TAMANHO_MAXIMO_SENHA

Role = Literal["ADMIN", "BARRACA"]


class LoginRequest(BaseModel):
    """Credencial da barraca (compartilhada) ou do login mestre."""

    login: str = Field(min_length=1, max_length=80)
    senha: str = Field(min_length=1, max_length=TAMANHO_MAXIMO_SENHA)

    @field_validator("login")
    @classmethod
    def normalizar_login(cls, valor: str) -> str:
        """Login é case-insensitive e sem espaços nas pontas."""
        return valor.strip().lower()


class TokenResponse(BaseModel):
    """Resposta do login: tokens + claims que o cliente precisa para rotear a UI."""

    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    expires_in: int
    role: Role
    barraca_id: uuid.UUID | None


class RefreshRequest(BaseModel):
    """Refresh token opaco devolvido no login."""

    refresh_token: str = Field(min_length=1)


class AccessTokenResponse(BaseModel):
    """Novo access token após `/auth/refresh`."""

    access_token: str
    token_type: str = "bearer"
    expires_in: int


class MeResponse(BaseModel):
    """Perfil autenticado + barraca (quando houver)."""

    id: uuid.UUID
    nome: str
    login: str
    role: Role
    ativo: bool
    barraca_id: uuid.UUID | None
    barraca_nome: str | None
    barraca_ativa: bool | None


class BarracaCreate(BaseModel):
    """Criação de barraca + credencial compartilhada pelo ADMIN."""

    nome: str = Field(min_length=3, max_length=120)
    login: str = Field(min_length=3, max_length=80, pattern=r"^[a-zA-Z0-9._-]+$")
    senha: str = Field(min_length=8, max_length=TAMANHO_MAXIMO_SENHA)

    @field_validator("login")
    @classmethod
    def normalizar_login(cls, valor: str) -> str:
        return valor.strip().lower()

    @field_validator("nome")
    @classmethod
    def normalizar_nome(cls, valor: str) -> str:
        return valor.strip()


class BarracaStatusUpdate(BaseModel):
    """Ativa/desativa o acesso da barraca."""

    ativa: bool


class ResetSenhaRequest(BaseModel):
    """Nova senha da credencial compartilhada da barraca."""

    senha_nova: str = Field(min_length=8, max_length=TAMANHO_MAXIMO_SENHA)


class BarracaResponse(BaseModel):
    """Barraca + credencial (nunca expõe o hash)."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    nome: str
    ativa: bool
    criado_em: datetime
    login: str | None = None
    usuario_id: uuid.UUID | None = None
    usuario_ativo: bool | None = None


class MensagemResponse(BaseModel):
    """Resposta simples de confirmação."""

    mensagem: str
