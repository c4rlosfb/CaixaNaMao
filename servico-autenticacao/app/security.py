"""Hash de senha (bcrypt) e emissão/validação de JWT (HS256) — ADR-008.

Senha nunca é comparada em claro: `bcrypt` já embute salt e é lento por design.
Refresh token é opaco (não JWT) e só o SHA-256 é persistido, para que um dump do
banco não permita reutilizar o token.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from datetime import timedelta
from functools import lru_cache

import bcrypt
import jwt

from app.config import settings
from app.models.entities import Usuario
from app.utils import utcnow

TAMANHO_MAXIMO_SENHA = 72  # limite do bcrypt: acima disso o hash ignora o excedente


def hash_senha(senha: str) -> str:
    """Gera o hash bcrypt da senha."""
    salgado = bcrypt.gensalt(rounds=settings.senha_bcrypt_rounds)
    return bcrypt.hashpw(senha.encode("utf-8"), salgado).decode("utf-8")


def verificar_senha(senha: str, senha_hash: str) -> bool:
    """Confere a senha contra o hash armazenado (False em hash malformado)."""
    try:
        return bcrypt.checkpw(senha.encode("utf-8"), senha_hash.encode("utf-8"))
    except ValueError:
        return False


@lru_cache(maxsize=1)
def _hash_dummy() -> str:
    """Hash descartável: gastar o mesmo tempo quando o login não existe."""
    return hash_senha(secrets.token_urlsafe(16))


def queimar_tempo_senha(senha: str) -> None:
    """Executa a verificação contra um hash descartável (anti-enumeração de login)."""
    verificar_senha(senha, _hash_dummy())


def criar_access_token(usuario: Usuario, *, auth_method: str = "password") -> tuple[str, int]:
    """Cria o access token com os claims de RBAC/multi-tenancy e identidade.

    Returns:
        (token, expires_in) — `expires_in` em segundos.
    """
    agora = utcnow()
    expira = agora + timedelta(minutes=settings.access_token_expire_minutes)
    provider = usuario.oauth_provider or "local"
    payload = {
        "sub": str(usuario.id),
        "role": usuario.role,
        "barraca_id": str(usuario.barraca_id) if usuario.barraca_id else None,
        "loja_id": str(usuario.loja_id) if usuario.loja_id else None,
        "email": usuario.email,
        "nome": usuario.nome,
        "oauth_provider": provider,
        "auth_method": auth_method,
        "iat": agora,
        "exp": expira,
        "jti": str(uuid.uuid4()),
    }
    token = jwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)
    return token, int((expira - agora).total_seconds())


def decodificar_access_token(token: str) -> dict:
    """Valida assinatura/expiração e devolve o payload.

    Raises:
        jwt.ExpiredSignatureError: token expirado.
        jwt.InvalidTokenError: assinatura/tipo/claims inválidos.
    """
    return jwt.decode(token, settings.jwt_secret, algorithms=[settings.jwt_algorithm])


def gerar_refresh_token() -> str:
    """Gera um refresh token opaco (não JWT) com 384 bits de entropia."""
    return secrets.token_urlsafe(48)


def hash_refresh_token(token: str) -> str:
    """SHA-256 do refresh token — é o que fica no banco."""
    return hashlib.sha256(token.encode("utf-8")).hexdigest()
