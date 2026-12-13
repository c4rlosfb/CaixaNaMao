"""Dependências FastAPI: sessão de banco e usuário autenticado (RBAC)."""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from typing import Annotated

import jwt
from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.db import AsyncSessionFactory
from app.models.entities import Barraca, Loja, Usuario
from app.security import decodificar_access_token

_bearer = HTTPBearer(auto_error=False)

ROLES_VALIDAS = frozenset({"ADMIN", "LOJA", "BARRACA"})


def _nao_autorizado(detalhe: str) -> HTTPException:
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detalhe,
        headers={"WWW-Authenticate": "Bearer"},
    )


async def get_sessao() -> AsyncGenerator[AsyncSession, None]:
    """Sessão assíncrona com commit/rollback automático por request."""
    async with AsyncSessionFactory() as session:
        try:
            yield session
            await session.commit()
        except Exception:
            await session.rollback()
            raise


async def get_current_user(
    credentials: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
    sessao: Annotated[AsyncSession, Depends(get_sessao)],
) -> Usuario:
    """Valida o Bearer JWT localmente e devolve o usuário dono do token.

    O token prova a identidade, mas o estado (ativo/barraca ativa) é conferido no
    banco a cada request: desativar uma barraca precisa valer na hora, não só
    quando o access token expirar.

    Raises:
        401: token ausente/expirado/inválido, usuário inexistente/inativo ou role divergente.
        403: barraca do usuário desativada.
    """
    if credentials is None:
        raise _nao_autorizado("Token ausente")

    try:
        payload = decodificar_access_token(credentials.credentials)
    except jwt.ExpiredSignatureError as exc:
        raise _nao_autorizado("Token expirado") from exc
    except jwt.InvalidTokenError as exc:
        raise _nao_autorizado("Token inválido") from exc

    sub = payload.get("sub")
    role = payload.get("role")
    if not sub or role not in ROLES_VALIDAS:
        raise _nao_autorizado("Token sem claims obrigatórios")

    try:
        usuario_id = uuid.UUID(str(sub))
    except (ValueError, AttributeError) as exc:
        raise _nao_autorizado("Token com 'sub' inválido") from exc

    usuario = await sessao.get(Usuario, usuario_id)
    if usuario is None or not usuario.ativo:
        raise _nao_autorizado("Usuário inativo ou inexistente")
    if usuario.role != role:
        # Role mudou depois da emissão: o token antigo deixa de valer.
        raise _nao_autorizado("Token não corresponde mais ao perfil do usuário")

    if usuario.role == "BARRACA":
        barraca = await sessao.get(Barraca, usuario.barraca_id)
        if barraca is None or not barraca.ativa:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Acesso da barraca desativado",
            )
        loja = await sessao.get(Loja, barraca.loja_id)
        if loja is None or not loja.ativa:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Acesso da loja desativado",
            )
    elif usuario.role == "LOJA":
        loja = await sessao.get(Loja, usuario.loja_id) if usuario.loja_id else None
        if loja is None or not loja.ativa:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Acesso da loja desativado",
            )

    return usuario


async def get_admin(
    usuario: Annotated[Usuario, Depends(get_current_user)],
) -> Usuario:
    """Exige o login mestre: `role == 'ADMIN'` (403 para BARRACA/LOJA)."""
    if usuario.role != "ADMIN":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Apenas o login mestre (ADMIN) pode acessar este recurso",
        )
    return usuario


async def get_loja(
    usuario: Annotated[Usuario, Depends(get_current_user)],
) -> Usuario:
    """Exige um operador `LOJA` (403 para ADMIN/BARRACA).

    O `loja_id` usado para escopar toda consulta vem sempre do banco
    (`usuario.loja_id`), nunca de query/body — é o que impede leitura cruzada.
    """
    if usuario.role != "LOJA" or usuario.loja_id is None:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Acesso restrito ao operador de loja (LOJA)",
        )
    return usuario
