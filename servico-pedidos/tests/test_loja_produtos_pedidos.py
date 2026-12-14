"""Testes de consulta gerencial de produtos e pedidos pelo perfil LOJA."""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient

from app.clients.loja_client import LojaClient, get_loja_client
from app.config import settings
from app.main import app
from app.tenancy import BARRACA_01_ID, BARRACA_02_ID
from tests.conftest import TEST_JWT_SECRET, make_test_token

LOJA_ID = uuid.UUID("cccccccc-3333-3333-3333-333333333333")


class FakeLojaClient(LojaClient):
    """Stub determinístico que autoriza um conjunto fixo de barracas."""

    def __init__(self, barracas_autorizadas: set[uuid.UUID]) -> None:
        super().__init__(base_url="http://auth-fake")
        self._barracas = barracas_autorizadas

    async def listar_barracas_autorizadas(self, authorization_header: str) -> set[uuid.UUID]:
        return set(self._barracas)


@pytest.fixture(autouse=True)
def _segredo_jwt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "jwt_secret", TEST_JWT_SECRET, raising=True)


@pytest.fixture
def _override_loja_b1():
    app.dependency_overrides[get_loja_client] = lambda: FakeLojaClient({BARRACA_01_ID})
    yield
    app.dependency_overrides.pop(get_loja_client, None)


def _headers_loja() -> dict[str, str]:
    token = make_test_token(role="LOJA", loja_id=LOJA_ID)
    return {"Authorization": f"Bearer {token}"}


async def test_loja_lista_produtos_da_propria_barraca(
    client: AsyncClient, _override_loja_b1
) -> None:
    resp = await client.get(f"/produtos?barraca_id={BARRACA_01_ID}", headers=_headers_loja())

    assert resp.status_code == 200
    itens = resp.json()
    assert len(itens) > 0
    assert all(p["barraca_id"] == str(BARRACA_01_ID) for p in itens)


async def test_loja_recebe_403_ao_consultar_produtos_de_outra_loja(
    client: AsyncClient, _override_loja_b1
) -> None:
    resp = await client.get(f"/produtos?barraca_id={BARRACA_02_ID}", headers=_headers_loja())

    assert resp.status_code == 403
    assert "loja" in resp.json()["detail"].lower()


async def test_loja_lista_produtos_sem_filtro_retorna_apenas_barracas_da_loja(
    client: AsyncClient, _override_loja_b1
) -> None:
    resp = await client.get("/produtos", headers=_headers_loja())

    assert resp.status_code == 200
    itens = resp.json()
    assert len(itens) > 0
    assert all(p["barraca_id"] == str(BARRACA_01_ID) for p in itens)


async def test_loja_lista_pedidos_da_propria_barraca_e_bloqueia_outra_loja(
    client: AsyncClient, _override_loja_b1
) -> None:
    # Cria 1 pedido como operador da Barraca 01
    token_b1 = make_test_token(role="BARRACA", barraca_id=BARRACA_01_ID)
    resp_create = await client.post(
        "/pedidos",
        headers={"Authorization": f"Bearer {token_b1}"},
        json={
            "itens": [
                {
                    "item_id": "11111111-1111-1111-1111-111111111111",
                    "quantidade": 2,
                    "preco_unitario": "5.50",
                }
            ]
        },
    )
    assert resp_create.status_code == 201
    pedido_criado = resp_create.json()

    # LOJA consulta pedidos da Barraca 01 (mesmo sendo outro usuario/vendedor_id)
    resp_ok = await client.get(f"/pedidos?barraca_id={BARRACA_01_ID}", headers=_headers_loja())
    assert resp_ok.status_code == 200
    dados = resp_ok.json()
    assert dados["total"] == 1
    assert dados["items"][0]["id"] == pedido_criado["id"]
    assert dados["items"][0]["total"] == "11.00"

    # LOJA tenta consultar pedidos da Barraca 02 (fora do escopo) -> 403
    resp_403 = await client.get(f"/pedidos?barraca_id={BARRACA_02_ID}", headers=_headers_loja())
    assert resp_403.status_code == 403
