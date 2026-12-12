"""Claims LOJA no JWT do servico-pedidos (hierarquia v2 — issue #90)."""

from __future__ import annotations

import uuid

import jwt
import pytest
from fastapi import HTTPException
from httpx import AsyncClient

from app.auth.jwt import ROLES_VALIDAS, TokenPayload, decode_token
from app.config import settings
from tests.conftest import TEST_JWT_SECRET, make_test_token

LOJA_ID = uuid.UUID("cccccccc-3333-3333-3333-333333333333")


@pytest.fixture(autouse=True)
def _segredo_jwt(monkeypatch: pytest.MonkeyPatch) -> None:
    """Os tokens abaixo são assinados com o segredo de teste."""
    monkeypatch.setattr(settings, "jwt_secret", TEST_JWT_SECRET, raising=True)


def _autorizacao(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_roles_validas_incluem_loja() -> None:
    assert ROLES_VALIDAS == {"ADMIN", "LOJA", "BARRACA"}


def test_token_loja_e_reconhecido_com_loja_id() -> None:
    payload = decode_token(make_test_token(role="LOJA", loja_id=LOJA_ID))

    assert payload.role == "LOJA"
    assert payload.is_loja is True
    assert payload.is_admin is False
    assert payload.barraca_id is None
    assert payload.loja_id == LOJA_ID


def test_token_loja_sem_loja_id_e_recusado() -> None:
    token = make_test_token(role="LOJA", loja_id=None)

    with pytest.raises(HTTPException) as exc:
        decode_token(token)

    assert exc.value.status_code == 401
    assert "loja_id" in exc.value.detail


def test_token_loja_com_barraca_id_e_recusado() -> None:
    claims = {
        "sub": str(uuid.uuid4()),
        "role": "LOJA",
        "loja_id": str(LOJA_ID),
        "barraca_id": str(uuid.uuid4()),
    }
    token = jwt.encode(claims, TEST_JWT_SECRET, algorithm="HS256")

    with pytest.raises(HTTPException) as exc:
        decode_token(token)

    assert exc.value.status_code == 401


def test_token_v1_barrraca_continua_valido_sem_loja() -> None:
    payload = decode_token(make_test_token(role="BARRACA"))

    assert payload.role == "BARRACA"
    assert payload.barraca_id is not None
    assert payload.loja_id is None


def test_token_payload_loja_direto() -> None:
    payload = TokenPayload(
        sub=str(uuid.uuid4()),
        role="LOJA",
        loja_id=str(LOJA_ID),
        email="loja@exemplo.com",
    )

    assert payload.role == "LOJA"
    assert payload.barraca_id is None
    assert payload.loja_id == LOJA_ID


async def test_loja_recebe_403_em_rota_de_operador_de_barraca(client: AsyncClient) -> None:
    """O token LOJA é válido e chega à rota, mas não opera como barraca."""
    headers = _autorizacao(make_test_token(role="LOJA", loja_id=LOJA_ID))

    resposta = await client.get(f"/estoque/cotas/{uuid.uuid4()}", headers=headers)

    assert resposta.status_code == 403
    assert "barraca" in resposta.json()["detail"].lower()


async def test_loja_nao_vaza_pedidos_de_barraca(client: AsyncClient) -> None:
    """Sem `barraca_id`, a listagem usa só o próprio `vendedor_id` (nada vaza)."""
    headers = _autorizacao(make_test_token(role="LOJA", loja_id=LOJA_ID))

    resposta = await client.get("/pedidos", headers=headers)

    assert resposta.status_code == 200
    assert resposta.json() == {"total": 0, "items": []}
