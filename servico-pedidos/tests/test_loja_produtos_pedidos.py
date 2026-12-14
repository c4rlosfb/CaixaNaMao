"""Testes de consulta gerencial de produtos e pedidos pelo perfil LOJA."""

from __future__ import annotations

import uuid

import httpx
import pytest
from fastapi import HTTPException
from httpx import AsyncClient

from app.clients.loja_client import LojaClient, get_loja_client
from app.config import settings
from app.main import app
from app.tenancy import BARRACA_01_ID, BARRACA_02_ID
from tests.conftest import TEST_JWT_SECRET, make_test_token

LOJA_ID = uuid.UUID("cccccccc-3333-3333-3333-333333333333")
LOJA_USER_ID = uuid.UUID("99999999-9999-4999-8999-999999999999")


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
    token = make_test_token(vendedor_id=LOJA_USER_ID, role="LOJA", loja_id=LOJA_ID)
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

    # LOJA sem barraca_id mantém comportamento padrão por vendedor_id (não vaza pedidos de barraca)
    resp_sem_filtro = await client.get("/pedidos", headers=_headers_loja())
    assert resp_sem_filtro.status_code == 200
    assert resp_sem_filtro.json() == {"total": 0, "items": []}


async def test_loja_get_produto_individual_respeita_escopo(
    client: AsyncClient, _override_loja_b1
) -> None:
    # Produto da Barraca 01 (Coxinha) -> 200
    resp_ok = await client.get(
        "/produtos/11111111-1111-1111-1111-111111111111",
        headers=_headers_loja(),
    )
    assert resp_ok.status_code == 200
    assert resp_ok.json()["barraca_id"] == str(BARRACA_01_ID)

    # Produto da Barraca 02 (Cachorro quente, fora da loja) -> 403
    resp_403 = await client.get(
        "/produtos/55555555-5555-5555-5555-555555555555",
        headers=_headers_loja(),
    )
    assert resp_403.status_code == 403
    assert "loja" in resp_403.json()["detail"].lower()


@pytest.mark.parametrize("status_auth,esperado", [(401, 401), (403, 403), (500, 503)])
async def test_loja_client_propaga_erros_do_auth(status_auth: int, esperado: int) -> None:
    def _handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(status_code=status_auth, json={"detail": "erro"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
        lc = LojaClient(base_url="http://auth-test", http_client=http_client)
        with pytest.raises(HTTPException) as exc:
            await lc.listar_barracas_autorizadas("Bearer token-fake")
        assert exc.value.status_code == esperado


async def test_loja_client_retorna_503_em_falha_de_rede() -> None:
    def _handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("auth offline", request=request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as http_client:
        lc = LojaClient(base_url="http://auth-test", http_client=http_client)
        with pytest.raises(HTTPException) as exc:
            await lc.listar_barracas_autorizadas("Bearer token-fake")
        assert exc.value.status_code == 503
