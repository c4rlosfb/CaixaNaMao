"""Validação local de JWT (HS256) — sem chamada de rede ao servico-autenticacao.

Decisão de arquitetura: ADR-001 + ADR-008 + ADR-011 + docs/arquitetura.md §6.
O segredo compartilhado é injetado via variável de ambiente JWT_SECRET.
Extrai `sub`, `role` (ADMIN | LOJA | BARRACA), `barraca_id`, `loja_id` e as
claims de identidade OAuth (`email`, `nome`, `oauth_provider`, `auth_method`)
com retrocompatibilidade para tokens locais/legados.
"""

from __future__ import annotations

import uuid
from typing import Any

import jwt
from fastapi import HTTPException, status

from app.config import settings
from app.tenancy import BARRACA_PADRAO_ID

ROLES_VALIDAS = frozenset({"ADMIN", "LOJA", "BARRACA"})
OAUTH_PROVIDERS_VALIDOS = frozenset({"google", "github", "local"})
AUTH_METHODS_VALIDOS = frozenset({"oauth2", "password"})


class TokenPayload:
    """Dados extraídos do JWT após validação bem-sucedida."""

    def __init__(self, sub: str, **kwargs: Any) -> None:
        self.vendedor_id = uuid.UUID(sub)

        raw_role = kwargs.get("role")
        if raw_role is None:
            # Retrocompatibilidade com tokens legados/demo sem claim `role`.
            self.role = "BARRACA"
        elif isinstance(raw_role, str) and raw_role in ROLES_VALIDAS:
            self.role = raw_role
        else:
            raise ValueError(f"Role inválida no token: {raw_role!r}")

        raw_barraca_id = kwargs.get("barraca_id")
        raw_loja_id = kwargs.get("loja_id")
        self.loja_id: uuid.UUID | None = (
            uuid.UUID(str(raw_loja_id)) if raw_loja_id is not None else None
        )

        if self.role == "ADMIN":
            self.barraca_id: uuid.UUID | None = (
                uuid.UUID(str(raw_barraca_id)) if raw_barraca_id is not None else None
            )
        elif self.role == "LOJA":
            # Hierarquia v2 (issue #90): o operador LOJA não pertence a uma
            # barraca; o escopo dele é a loja e é sempre obrigatório.
            if raw_barraca_id is not None:
                raise ValueError("Role LOJA não pode carregar 'barraca_id'")
            if self.loja_id is None:
                raise ValueError("Campo 'loja_id' obrigatório para role LOJA")
            self.barraca_id = None
        elif raw_barraca_id is None:
            # Em produção/homologação (`permitir_dev_tokens=False`), `barraca_id` é
            # obrigatório para tokens BARRACA. O fallback para a barraca padrão só é
            # liberado explicitamente quando `PERMITIR_DEV_TOKENS=true`.
            if not settings.permitir_dev_tokens:
                raise ValueError("Campo 'barraca_id' obrigatório para role BARRACA")
            self.barraca_id = BARRACA_PADRAO_ID
        else:
            self.barraca_id = uuid.UUID(str(raw_barraca_id))

        # Claims de identidade OAuth (Issue #62 / #63) com fallback seguro.
        raw_email = kwargs.get("email")
        self.actor_email: str | None = (
            str(raw_email).strip() if isinstance(raw_email, str) and raw_email.strip() else None
        )
        raw_nome = kwargs.get("nome")
        self.actor_nome: str | None = (
            str(raw_nome).strip() if isinstance(raw_nome, str) and raw_nome.strip() else None
        )

        raw_provider = kwargs.get("oauth_provider")
        if isinstance(raw_provider, str) and raw_provider.strip().lower() in OAUTH_PROVIDERS_VALIDOS:
            self.oauth_provider: str = raw_provider.strip().lower()
        else:
            self.oauth_provider = "local"

        raw_method = kwargs.get("auth_method")
        if isinstance(raw_method, str) and raw_method.strip().lower() in AUTH_METHODS_VALIDOS:
            self.auth_method: str = raw_method.strip().lower()
        else:
            self.auth_method = "oauth2" if self.oauth_provider in ("google", "github") else "password"

        self.extra = kwargs

    @property
    def is_admin(self) -> bool:
        return self.role == "ADMIN"

    @property
    def is_loja(self) -> bool:
        return self.role == "LOJA"

    @property
    def actor_label(self) -> str:
        """Identificador amigável do operador para logs estruturados."""
        return self.actor_email or str(self.vendedor_id)


def decode_token(token: str) -> TokenPayload:
    """Decodifica e valida um JWT HS256.

    Raises:
        HTTPException 401: se o token for inválido, expirado ou malformado.
    """
    try:
        payload = jwt.decode(
            token,
            settings.jwt_secret,
            algorithms=[settings.jwt_algorithm],
        )
        sub = payload.get("sub")
        if not sub:
            raise ValueError("Campo 'sub' ausente no token")
        return TokenPayload(sub=sub, **{k: v for k, v in payload.items() if k != "sub"})
    except jwt.ExpiredSignatureError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Token expirado",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
    except (jwt.InvalidTokenError, ValueError) as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Token inválido: {exc}",
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc
