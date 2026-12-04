"""Testes dos helpers de segurança: bcrypt, claims e refresh token."""

from __future__ import annotations

import uuid
from datetime import timedelta

import jwt
import pytest

from app.config import settings
from app.models.entities import Usuario
from app.security import (
    criar_access_token,
    decodificar_access_token,
    gerar_refresh_token,
    hash_refresh_token,
    hash_senha,
    verificar_senha,
)
from app.utils import como_utc, expirado, utcnow
from tests.conftest import TEST_JWT_SECRET


def _usuario(role: str = "BARRACA", barraca_id: uuid.UUID | None = None) -> Usuario:
    if role == "BARRACA" and barraca_id is None:
        barraca_id = uuid.uuid4()
    return Usuario(
        id=uuid.uuid4(),
        nome="Teste",
        login="teste",
        senha_hash="x",
        role=role,
        barraca_id=barraca_id if role == "BARRACA" else None,
        ativo=True,
    )


def test_hash_e_verificacao_de_senha() -> None:
    senha = "senha-super-secreta"
    hash_1 = hash_senha(senha)
    hash_2 = hash_senha(senha)

    assert hash_1 != hash_2, "bcrypt deve usar salt aleatório"
    assert verificar_senha(senha, hash_1) is True
    assert verificar_senha("outra-senha", hash_1) is False


def test_verificar_senha_com_hash_malformado_retorna_false() -> None:
    assert verificar_senha("qualquer", "nao-e-um-hash-bcrypt") is False


def test_access_token_barraca_tem_claims_obrigatorios() -> None:
    usuario = _usuario("BARRACA")
    token, expires_in = criar_access_token(usuario)
    payload = jwt.decode(token, TEST_JWT_SECRET, algorithms=["HS256"])

    assert payload["sub"] == str(usuario.id)
    assert payload["role"] == "BARRACA"
    assert payload["barraca_id"] == str(usuario.barraca_id)
    assert payload["exp"] - payload["iat"] == settings.access_token_expire_minutes * 60
    assert expires_in == settings.access_token_expire_minutes * 60
    assert uuid.UUID(payload["jti"]).version == 4


def test_access_token_admin_tem_barraca_id_nulo() -> None:
    usuario = _usuario("ADMIN", barraca_id=None)
    token, _ = criar_access_token(usuario)
    payload = jwt.decode(token, TEST_JWT_SECRET, algorithms=["HS256"])

    assert payload["role"] == "ADMIN"
    assert payload["barraca_id"] is None


def test_decodificar_token_com_assinatura_errada_falha() -> None:
    usuario = _usuario()
    token, _ = criar_access_token(usuario)

    with pytest.raises(jwt.InvalidSignatureError):
        jwt.decode(token, "outro-segredo", algorithms=["HS256"])


def test_decodificar_token_expirado_falha() -> None:
    usuario = _usuario()
    payload = {
        "sub": str(usuario.id),
        "role": "BARRACA",
        "barraca_id": str(usuario.barraca_id),
        "iat": utcnow() - timedelta(hours=2),
        "exp": utcnow() - timedelta(hours=1),
        "jti": str(uuid.uuid4()),
    }
    token = jwt.encode(payload, TEST_JWT_SECRET, algorithm="HS256")

    with pytest.raises(jwt.ExpiredSignatureError):
        decodificar_access_token(token)


def test_refresh_token_e_opaco_e_hash_e_deterministico() -> None:
    token = gerar_refresh_token()

    assert len(token) >= 48
    assert token.count(".") != 2, "refresh não pode ser um JWT"
    assert hash_refresh_token(token) == hash_refresh_token(token)
    assert len(hash_refresh_token(token)) == 64
    assert hash_refresh_token("outro") != hash_refresh_token(token)


def test_expirado_normaliza_datetime_naive_do_sqlite() -> None:
    naive_passado = (utcnow() - timedelta(minutes=1)).replace(tzinfo=None)
    naive_futuro = (utcnow() + timedelta(minutes=1)).replace(tzinfo=None)

    assert expirado(naive_passado) is True
    assert expirado(naive_futuro) is False
    assert como_utc(naive_passado).tzinfo is not None
