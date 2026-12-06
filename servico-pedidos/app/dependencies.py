"""Dependências FastAPI injetáveis: sessão de banco, autenticação JWT e RBAC."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from typing import Annotated

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.jwt import TokenPayload, decode_token
from app.db import AsyncSessionFactory
from app.telemetry import set_actor_context


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Fornece uma sessão assíncrona do SQLAlchemy com commit/rollback automático."""
    async with AsyncSessionFactory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


# ---------------------------------------------------------------------------
# Autenticação via Bearer JWT e controle de acesso (RBAC — ADR-008)
# ---------------------------------------------------------------------------

_bearer = HTTPBearer(auto_error=True)
_bearer_opcional = HTTPBearer(auto_error=False)


async def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials, Depends(_bearer)],
) -> TokenPayload:
    """Valida o Bearer JWT localmente (HS256), propaga o ator e retorna o payload.

    Raises:
        HTTPException 401: token expirado ou inválido.
        HTTPException 403: header Authorization ausente.
    """
    user = decode_token(credentials.credentials)
    set_actor_context(
        actor_id=str(user.vendedor_id),
        actor_email=user.actor_email,
        oauth_provider=user.oauth_provider,
    )
    return user


async def get_optional_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer_opcional)],
) -> TokenPayload | None:
    """Retorna o payload do JWT quando o header Authorization está presente, ou None."""
    if credentials is None:
        return None
    user = decode_token(credentials.credentials)
    set_actor_context(
        actor_id=str(user.vendedor_id),
        actor_email=user.actor_email,
        oauth_provider=user.oauth_provider,
    )
    return user


async def require_barraca(
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
) -> TokenPayload:
    """Exige um usuário autenticado com role BARRACA e `barraca_id` definido."""
    if current_user.role != "BARRACA" or current_user.barraca_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Operação restrita a operadores de barraca",
        )
    return current_user


async def require_admin(
    current_user: Annotated[TokenPayload, Depends(get_current_user)],
) -> TokenPayload:
    """Exige um usuário autenticado com role ADMIN (login mestre)."""
    if current_user.role != "ADMIN":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Acesso restrito ao login mestre (ADMIN)",
        )
    return current_user
