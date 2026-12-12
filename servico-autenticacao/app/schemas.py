"""Schemas Pydantic do servico-autenticacao (contrato REST)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.security import TAMANHO_MAXIMO_SENHA

Role = Literal["ADMIN", "LOJA", "BARRACA"]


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
    loja_id: uuid.UUID | None = None
    nome: str | None = None
    email: str | None = None
    oauth_provider: str | None = None
    auth_method: str | None = None
    nome_barraca: str | None = None
    nome_loja: str | None = None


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
    loja_id: uuid.UUID | None = None
    nome_loja: str | None = None
    email: str | None = None
    oauth_provider: str | None = None
    auth_method: str = "password"
    avatar_url: str | None = None


class BarracaCreate(BaseModel):
    """Criação de barraca + credencial compartilhada pelo ADMIN.

    `loja_id` é opcional para retrocompatibilidade: sem ele, a barraca nasce
    na loja padrão (v1). O ADMIN pode criar barracas em qualquer loja; o
    operador `LOJA` só na própria (`/auth/loja/barracas`).
    """

    nome: str = Field(min_length=3, max_length=120)
    login: str = Field(min_length=3, max_length=80, pattern=r"^[a-zA-Z0-9._-]+$")
    senha: str = Field(min_length=8, max_length=TAMANHO_MAXIMO_SENHA)
    loja_id: uuid.UUID | None = None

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
    loja_id: uuid.UUID | None = None
    login: str | None = None
    usuario_id: uuid.UUID | None = None
    usuario_ativo: bool | None = None


class BarracaUpdate(BaseModel):
    """Atualização parcial da barraca pelo operador `LOJA` (própria loja)."""

    nome: str | None = Field(default=None, min_length=3, max_length=120)
    ativa: bool | None = None

    @field_validator("nome")
    @classmethod
    def normalizar_nome(cls, valor: str | None) -> str | None:
        return valor.strip() if valor is not None else None


class LojaCreate(BaseModel):
    """Criação de loja pelo ADMIN (hierarquia v2, issue #90)."""

    nome: str = Field(min_length=3, max_length=120)
    slug: str = Field(min_length=3, max_length=80, pattern=r"^[a-z0-9][a-z0-9-]*$")
    ativa: bool = True

    @field_validator("slug")
    @classmethod
    def normalizar_slug(cls, valor: str) -> str:
        return valor.strip().lower()

    @field_validator("nome")
    @classmethod
    def normalizar_nome(cls, valor: str) -> str:
        return valor.strip()


class LojaUpdate(BaseModel):
    """Atualização parcial da loja: nome e/ou ativação."""

    nome: str | None = Field(default=None, min_length=3, max_length=120)
    ativa: bool | None = None

    @field_validator("nome")
    @classmethod
    def normalizar_nome(cls, valor: str | None) -> str | None:
        return valor.strip() if valor is not None else None


class LojaResponse(BaseModel):
    """Loja exposta ao ADMIN e usada para escopar o perfil LOJA."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    nome: str
    slug: str
    ativa: bool
    criado_em: datetime
    total_barracas: int = 0


class MensagemResponse(BaseModel):
    """Resposta simples de confirmação."""

    mensagem: str


# ---------------------------------------------------------------------------
# OAuth 2.0 / PKCE (issue #62)
# ---------------------------------------------------------------------------

OAuthProvider = Literal["google", "github"]
AuditOAuthProvider = Literal["google", "github", "local"]
ServicoOrigem = Literal["servico-autenticacao", "servico-pedidos", "servico-estoque"]


class OAuthLoginResponse(BaseModel):
    """URL de autorização do provedor + state que o PWA deve guardar."""

    authorization_url: str
    state: str
    provider: OAuthProvider
    expires_in: int


class OAuthCallbackRequest(BaseModel):
    """Callback do provedor: code + state + verifier PKCE.

    `redirect_uri` é opcional porque o servidor usa a URI que ficou gravada
    junto ao state; quando enviada, precisa ser exatamente a mesma.
    """

    code: str = Field(min_length=1, max_length=2048)
    state: str = Field(min_length=16, max_length=128)
    code_verifier: str = Field(
        min_length=43,
        max_length=128,
        pattern=r"^[A-Za-z0-9\-._~]+$",
    )
    redirect_uri: str | None = Field(default=None, max_length=500)


# ---------------------------------------------------------------------------
# Auditoria (issue #62)
# ---------------------------------------------------------------------------


class AuditEventCreate(BaseModel):
    """Evento enviado pelos microsserviços ao endpoint interno de auditoria."""

    usuario_id: uuid.UUID | None = None
    actor_email: str | None = Field(default=None, max_length=320)
    actor_nome: str | None = Field(default=None, max_length=120)
    oauth_provider: AuditOAuthProvider | None = None
    role: Role | None = None
    barraca_id: uuid.UUID | None = None
    loja_id: uuid.UUID | None = None
    terminal_id: uuid.UUID | None = None
    servico_origem: ServicoOrigem
    acao: str = Field(min_length=1, max_length=60)
    recurso_tipo: str | None = Field(default=None, max_length=40)
    recurso_id: str | None = Field(default=None, max_length=120)
    detalhes: dict[str, Any] = Field(default_factory=dict)
    correlation_id: uuid.UUID | None = None
    request_id: uuid.UUID | None = None
    ip_origem: str | None = Field(default=None, max_length=45)
    sucesso: bool = True


class AuditEventResponse(BaseModel):
    """Confirmação de ingestão de um evento de auditoria."""

    id: uuid.UUID
    criado_em: datetime
    sucesso: bool


class AuditLogResponse(BaseModel):
    """Item da trilha de auditoria exposto ao PWA/ADMIN."""

    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    usuario_id: uuid.UUID | None
    actor_email: str | None
    actor_nome: str | None
    oauth_provider: str | None
    role: str | None
    barraca_id: uuid.UUID | None
    loja_id: uuid.UUID | None = None
    terminal_id: uuid.UUID | None
    servico_origem: str
    acao: str
    recurso_tipo: str | None
    recurso_id: str | None
    detalhes: dict[str, Any]
    correlation_id: uuid.UUID | None
    request_id: uuid.UUID | None
    ip_origem: str | None
    sucesso: bool
    criado_em: datetime
    # Campos derivados para a tabela do PWA (#64); o contrato canônico é
    # `sucesso`/`recurso_tipo`/`recurso_id`.
    status: str
    recurso: str | None
    auth_method: str


class AuditLogListResponse(BaseModel):
    """Lista paginada de eventos; `itens` é o nome consumido pelo PWA."""

    total: int
    limit: int
    offset: int
    itens: list[AuditLogResponse]
