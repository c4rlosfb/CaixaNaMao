"""Testes de integração dos endpoints REST de pedidos."""

from __future__ import annotations

import uuid

import pytest
from httpx import AsyncClient

from tests.conftest import TEST_VENDEDOR_ID, make_test_token

pytestmark = pytest.mark.asyncio


VALID_TOKEN = make_test_token()

PAYLOAD_VALIDO = {
    "itens": [
        {
            "item_id": str(uuid.uuid4()),
            "quantidade": 2,
            "preco_unitario": "15.50",
        }
    ]
}


# ---------------------------------------------------------------------------
# POST /pedidos
# ---------------------------------------------------------------------------

async def test_criar_pedido_sucesso(client: AsyncClient) -> None:
    response = await client.post(
        "/pedidos",
        json=PAYLOAD_VALIDO,
        headers={"Authorization": f"Bearer {VALID_TOKEN}"},
    )
    assert response.status_code == 201
    data = response.json()
    assert data["status"] == "CONFIRMADO"
    assert data["vendedor_id"] == str(TEST_VENDEDOR_ID)
    assert len(data["itens"]) == 1
    assert "id" in data


async def test_criar_pedido_sem_autenticacao(client: AsyncClient) -> None:
    response = await client.post("/pedidos", json=PAYLOAD_VALIDO)
    assert response.status_code == 403  # HTTPBearer retorna 403 quando ausente


async def test_criar_pedido_token_invalido(client: AsyncClient) -> None:
    response = await client.post(
        "/pedidos",
        json=PAYLOAD_VALIDO,
        headers={"Authorization": "Bearer token.invalido.aqui"},
    )
    assert response.status_code == 401


async def test_criar_pedido_token_expirado(client: AsyncClient) -> None:
    token = make_test_token(expired=True)
    response = await client.post(
        "/pedidos",
        json=PAYLOAD_VALIDO,
        headers={"Authorization": f"Bearer {token}"},
    )
    assert response.status_code == 401


async def test_criar_pedido_estoque_insuficiente(client_estoque_insuficiente: AsyncClient) -> None:
    response = await client_estoque_insuficiente.post(
        "/pedidos",
        json=PAYLOAD_VALIDO,
        headers={"Authorization": f"Bearer {VALID_TOKEN}"},
    )

    assert response.status_code == 422
    assert "insuficiente" in response.json()["detail"].lower()


async def test_criar_pedido_sem_itens(client: AsyncClient) -> None:
    response = await client.post(
        "/pedidos",
        json={"itens": []},
        headers={"Authorization": f"Bearer {VALID_TOKEN}"},
    )
    assert response.status_code == 422  # validação Pydantic


async def test_criar_pedido_quantidade_zero(client: AsyncClient) -> None:
    payload = {
        "itens": [{"item_id": str(uuid.uuid4()), "quantidade": 0, "preco_unitario": "10.00"}]
    }
    response = await client.post(
        "/pedidos",
        json=payload,
        headers={"Authorization": f"Bearer {VALID_TOKEN}"},
    )
    assert response.status_code == 422


# ---------------------------------------------------------------------------
# GET /pedidos/{id}
# ---------------------------------------------------------------------------

async def test_get_pedido_sucesso(client: AsyncClient) -> None:
    # Cria o pedido primeiro
    create_resp = await client.post(
        "/pedidos",
        json=PAYLOAD_VALIDO,
        headers={"Authorization": f"Bearer {VALID_TOKEN}"},
    )
    assert create_resp.status_code == 201
    pedido_id = create_resp.json()["id"]

    # Consulta
    get_resp = await client.get(
        f"/pedidos/{pedido_id}",
        headers={"Authorization": f"Bearer {VALID_TOKEN}"},
    )
    assert get_resp.status_code == 200
    assert get_resp.json()["id"] == pedido_id


async def test_get_pedido_nao_encontrado(client: AsyncClient) -> None:
    response = await client.get(
        f"/pedidos/{uuid.uuid4()}",
        headers={"Authorization": f"Bearer {VALID_TOKEN}"},
    )
    assert response.status_code == 404


async def test_get_pedido_outro_vendedor(client: AsyncClient) -> None:
    # Cria pedido com vendedor A
    create_resp = await client.post(
        "/pedidos",
        json=PAYLOAD_VALIDO,
        headers={"Authorization": f"Bearer {VALID_TOKEN}"},
    )
    pedido_id = create_resp.json()["id"]

    # Tenta acessar com vendedor B
    token_b = make_test_token(vendedor_id=uuid.uuid4())
    get_resp = await client.get(
        f"/pedidos/{pedido_id}",
        headers={"Authorization": f"Bearer {token_b}"},
    )
    assert get_resp.status_code == 403


# ---------------------------------------------------------------------------
# GET /pedidos (listagem)
# ---------------------------------------------------------------------------

async def test_listar_pedidos(client: AsyncClient) -> None:
    # Cria 2 pedidos
    for _ in range(2):
        await client.post(
            "/pedidos",
            json=PAYLOAD_VALIDO,
            headers={"Authorization": f"Bearer {VALID_TOKEN}"},
        )

    response = await client.get(
        "/pedidos",
        headers={"Authorization": f"Bearer {VALID_TOKEN}"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["total"] == 2
    assert len(data["items"]) == 2


# ---------------------------------------------------------------------------
# PATCH /pedidos/{id}/cancelar
# ---------------------------------------------------------------------------

async def test_listar_pedidos_usa_sessao_de_leitura(
    client: AsyncClient, session_factory
) -> None:
    """A listagem GET /pedidos usa a sessão de leitura (réplica) da issue #96."""
    from app.db import get_read_db
    from app.main import app

    usada = {"valor": False}

    async def _leitura():
        usada["valor"] = True
        async with session_factory() as sessao:
            yield sessao

    app.dependency_overrides[get_read_db] = _leitura
    response = await client.get(
        "/pedidos",
        headers={"Authorization": f"Bearer {VALID_TOKEN}"},
    )

    assert response.status_code == 200
    assert usada["valor"] is True


async def test_cancelar_pedido_sucesso(client: AsyncClient) -> None:
    create_resp = await client.post(
        "/pedidos",
        json=PAYLOAD_VALIDO,
        headers={"Authorization": f"Bearer {VALID_TOKEN}"},
    )
    pedido_id = create_resp.json()["id"]

    cancel_resp = await client.patch(
        f"/pedidos/{pedido_id}/cancelar",
        headers={"Authorization": f"Bearer {VALID_TOKEN}"},
    )
    assert cancel_resp.status_code == 200
    assert cancel_resp.json()["status"] == "CANCELADO"


async def test_cancelar_pedido_ja_cancelado(client: AsyncClient) -> None:
    create_resp = await client.post(
        "/pedidos",
        json=PAYLOAD_VALIDO,
        headers={"Authorization": f"Bearer {VALID_TOKEN}"},
    )
    pedido_id = create_resp.json()["id"]

    await client.patch(
        f"/pedidos/{pedido_id}/cancelar",
        headers={"Authorization": f"Bearer {VALID_TOKEN}"},
    )
    # Segunda tentativa
    resp = await client.patch(
        f"/pedidos/{pedido_id}/cancelar",
        headers={"Authorization": f"Bearer {VALID_TOKEN}"},
    )
    assert resp.status_code == 409


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------

async def test_health(client: AsyncClient) -> None:
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


# ---------------------------------------------------------------------------
# Limites de entrada (review: validação precisa barrar antes do banco)
# ---------------------------------------------------------------------------
async def test_criar_pedido_preco_acima_do_numeric_12_2(client: AsyncClient) -> None:
    """Preço que não cabe em NUMERIC(12,2) precisa ser 422, não 500 do banco."""
    payload = {
        "itens": [
            {"item_id": str(uuid.uuid4()), "quantidade": 1, "preco_unitario": "999999999999999999.99"}
        ]
    }

    response = await client.post(
        "/pedidos", json=payload, headers={"Authorization": f"Bearer {VALID_TOKEN}"}
    )

    assert response.status_code == 422


async def test_criar_pedido_com_mais_de_100_itens(client: AsyncClient) -> None:
    payload = {
        "itens": [
            {"item_id": str(uuid.uuid4()), "quantidade": 1, "preco_unitario": "1.00"}
            for _ in range(101)
        ]
    }

    response = await client.post(
        "/pedidos", json=payload, headers={"Authorization": f"Bearer {VALID_TOKEN}"}
    )

    assert response.status_code == 422


async def test_criar_pedido_total_acima_do_limite_da_coluna(client: AsyncClient) -> None:
    """Soma válida por item, mas que estoura NUMERIC(12,2) no total."""
    payload = {
        "itens": [
            {"item_id": str(uuid.uuid4()), "quantidade": 2, "preco_unitario": "9999999999.99"}
        ]
    }

    response = await client.post(
        "/pedidos", json=payload, headers={"Authorization": f"Bearer {VALID_TOKEN}"}
    )

    assert response.status_code == 422
    assert "NUMERIC(12,2)" in response.json()["detail"]


async def test_criar_pedido_recusa_preco_unitario_adulterado_do_catalogo(
    client: AsyncClient, mock_estoque_ok
) -> None:
    """Cliente não pode comprar Coxinha (R$ 5,50) enviando preco_unitario=0.01."""
    payload = {
        "itens": [
            {
                "item_id": "11111111-1111-1111-1111-111111111111",
                "quantidade": 10,
                "preco_unitario": "0.01",
            }
        ]
    }
    response = await client.post(
        "/pedidos", json=payload, headers={"Authorization": f"Bearer {VALID_TOKEN}"}
    )

    assert response.status_code == 422
    assert "divergente" in response.json()["detail"].lower()
    mock_estoque_ok.check_and_reserve.assert_not_awaited()


async def test_criar_pedido_recusa_item_de_outra_barraca_no_catalogo(
    client: AsyncClient, mock_estoque_ok
) -> None:
    """Barraca 01 não pode pedir item exclusivo da Barraca 02 (Cachorro quente)."""
    payload = {
        "itens": [
            {
                "item_id": "55555555-5555-5555-5555-555555555555",
                "quantidade": 1,
                "preco_unitario": "10.00",
            }
        ]
    }
    response = await client.post(
        "/pedidos", json=payload, headers={"Authorization": f"Bearer {VALID_TOKEN}"}
    )

    assert response.status_code == 422
    assert "barraca" in response.json()["detail"].lower()
    mock_estoque_ok.check_and_reserve.assert_not_awaited()
