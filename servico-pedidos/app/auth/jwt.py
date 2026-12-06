"""Validação local de JWT (HS256) — sem chamada de rede ao servico-autenticacao.

Decisão de arquitetura: ADR-001 + ADR-008 + docs/arquitetura.md §6.
O segredo compartilhado é injetado via variável de ambiente JWT_SECRET.
Extrai `sub`, `role` (ADMIN | BARRACA) e `barraca_id` para isolamento multi-tenant.
"""

from __future__ import annotations

import uuid
from typing import Any

import jwt
from fastapi import HTTPException, status

from app.config import settings
from app.tenancy import BARRACA_PADRAO_ID

ROLES_VALIDAS = frozenset({"ADMIN", "BARRACA"})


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
        if self.role == "ADMIN":
            self.barraca_id: uuid.UUID | None = (
                uuid.UUID(str(raw_barraca_id)) if raw_barraca_id is not None else None
            )
        elif raw_barraca_id is None:
            # Em produção/homologação (`permitir_dev_tokens=False`), `barraca_id` é
            # obrigatório para tokens BARRACA. O fallback para a barraca padrão só é
            # liberado explicitamente quando `PERMITIR_DEV_TOKENS=true`.
            if not settings.permitir_dev_tokens:
                raise ValueError("Campo 'barraca_id' obrigatório para role BARRACA")
            self.barraca_id = BARRACA_PADRAO_ID
        else:
            self.barraca_id = uuid.UUID(str(raw_barraca_id))

        self.extra = kwargs

    @property
    def is_admin(self) -> bool:
        return self.role == "ADMIN"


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
