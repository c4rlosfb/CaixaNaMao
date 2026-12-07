"""Testes de integração da Issue #52 — Cotas Escrow, Sync Offline em Lote,
Multi-Tenancy e Recuperação Administrativa (ADMIN).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from httpx import AsyncClient
from sqlalchemy import func, select

from app.clients.estoque_client import (
    AlocarCotaResult,
    ConsumoCotaResult,
    CotaTerminalResult,
    DevolverCotaResult,
    EstoqueClient,
    ListarCotasResult,
    StatusCota,
)
from app.config import settings
from app.models.enums import StatusPedido
from app.models.pedido import Pedido
from app.services.pedido_service import aguardar_publicacoes
from app.tenancy import BARRACA_01_ID, BARRACA_02_ID
from tests.conftest import make_test_token

pytestmark = pytest.mark.asyncio

COXINHA_ID = uuid.UUID("11111111-1111-1111-1111-111111111111")
PASTEL_ID = uuid.UUID("22222222-2222-2222-2222-222222222222")
CACHORRO_QUENTE_ID = uuid.UUID("55555555-5555-5555-5555-555555555555")
SUCO_ID = uuid.UUID("66666666-6666-6666-6666-666666666666")


def _headers_barraca(barraca_id: uuid.UUID, vendedor_id: uuid.UUID | None = None) -> dict[str, str]:
    token = make_test_token(
        vendedor_id=vendedor_id or uuid.uuid4(),
        role="BARRACA",
        barraca_id=barraca_id,
    )
    return {"Authorization": f"Bearer {token}"}


def _headers_admin() -> dict[str, str]:
    token = make_test_token(vendedor_id=uuid.uuid4(), role="ADMIN", barraca_id=None)
    return {"Authorization": f"Bearer {token}"}


# ---------------------------------------------------------------------------
# Multi-tenancy em /produtos e validação RBAC do JWT
# ---------------------------------------------------------------------------


async def test_produtos_filtra_por_barraca_do_jwt(client: AsyncClient) -> None:
    resp_b1 = await client.get("/produtos", headers=_headers_barraca(BARRACA_01_ID))
    assert resp_b1.status_code == 200
    itens_b1 = resp_b1.json()
    assert len(itens_b1) == 4
    assert all(p["barraca_id"] == str(BARRACA_01_ID) for p in itens_b1)

    resp_b2 = await client.get("/produtos", headers=_headers_barraca(BARRACA_02_ID))
    assert resp_b2.status_code == 200
    itens_b2 = resp_b2.json()
    assert len(itens_b2) == 2
    assert {p["nome"] for p in itens_b2} == {"Cachorro quente", "Suco natural"}
    assert all(p["barraca_id"] == str(BARRACA_02_ID) for p in itens_b2)

    # Barraca 01 não pode consultar produto da Barraca 02 nem passando query param
    resp_detalhe_proibido = await client.get(
        f"/produtos/{CACHORRO_QUENTE_ID}",
        headers=_headers_barraca(BARRACA_01_ID),
    )
    assert resp_detalhe_proibido.status_code == 404

    resp_tentativa_filtro = await client.get(
        f"/produtos?barraca_id={BARRACA_02_ID}",
        headers=_headers_barraca(BARRACA_01_ID),
    )
    assert resp_tentativa_filtro.status_code == 200
    assert all(p["barraca_id"] == str(BARRACA_01_ID) for p in resp_tentativa_filtro.json())


async def test_produtos_admin_pode_listar_todos_ou_filtrar_por_barraca(client: AsyncClient) -> None:
    resp_todos = await client.get("/produtos", headers=_headers_admin())
    assert resp_todos.status_code == 200
    assert len(resp_todos.json()) == 6

    resp_b2 = await client.get(
        f"/produtos?barraca_id={BARRACA_02_ID}",
        headers=_headers_admin(),
    )
    assert resp_b2.status_code == 200
    assert len(resp_b2.json()) == 2


async def test_jwt_com_role_invalida_retorna_401(client: AsyncClient) -> None:
    token_invalido = make_test_token(role="SUPERUSER", barraca_id=BARRACA_01_ID)
    resp = await client.get("/pedidos", headers={"Authorization": f"Bearer {token_invalido}"})
    assert resp.status_code == 401


# ---------------------------------------------------------------------------
# Rotas de cota Escrow: /estoque/cotas/*
# ---------------------------------------------------------------------------


async def test_alocar_cota_sucesso_e_idempotency_key(
    client: AsyncClient,
    mock_estoque_ok: EstoqueClient,
) -> None:
    terminal_id = uuid.uuid4()
    headers = {
        **_headers_barraca(BARRACA_01_ID),
        "Idempotency-Key": "alocacao-demo-01",
    }
    payload = {
        "terminal_id": str(terminal_id),
        "itens": [{"item_id": str(COXINHA_ID), "quantidade": 5}],
        "ttl_segundos": 3600,
    }

    resp_1 = await client.post("/estoque/cotas/alocar", json=payload, headers=headers)
    resp_2 = await client.post("/estoque/cotas/alocar", json=payload, headers=headers)

    assert resp_1.status_code == 200
    assert resp_2.status_code == 200
    body = resp_1.json()
    assert body["sucesso"] is True
    assert body["status"] == "CONFIRMADO"
    assert len(body["cotas"]) == 1
    assert body["cotas"][0]["item_id"] == str(COXINHA_ID)
    assert body["cotas"][0]["item_nome"] == "Coxinha"
    assert body["cotas"][0]["quantidade_alocada"] == 5

    # Mesma Idempotency-Key gera o mesmo request_uuid determinístico no gRPC
    req_uuid_1 = mock_estoque_ok.alocar_cota_terminal.call_args_list[0].kwargs["request_uuid"]
    req_uuid_2 = mock_estoque_ok.alocar_cota_terminal.call_args_list[1].kwargs["request_uuid"]
    assert req_uuid_1 == req_uuid_2
    assert mock_estoque_ok.alocar_cota_terminal.call_args_list[0].kwargs["barraca_id"] == BARRACA_01_ID


async def test_alocar_cota_estoque_insuficiente_retorna_422(
    client_estoque_insuficiente: AsyncClient,
) -> None:
    payload = {
        "terminal_id": str(uuid.uuid4()),
        "itens": [{"item_id": str(COXINHA_ID), "quantidade": 50}],
    }
    resp = await client_estoque_insuficiente.post(
        "/estoque/cotas/alocar",
        json=payload,
        headers=_headers_barraca(BARRACA_01_ID),
    )
    assert resp.status_code == 422
    assert "insuficiente" in resp.json()["detail"].lower()


async def test_alocar_cota_circuito_aberto_retorna_503_com_retry_after(
    client: AsyncClient,
    mock_estoque_ok: EstoqueClient,
) -> None:
    mock_estoque_ok.alocar_cota_terminal = AsyncMock(
        return_value=AlocarCotaResult(
            sucesso=False,
            status=StatusCota.INDISPONIVEL,
            mensagem="Serviço de estoque indisponível (circuito aberto)",
        )
    )
    resp = await client.post(
        "/estoque/cotas/alocar",
        json={
            "terminal_id": str(uuid.uuid4()),
            "itens": [{"item_id": str(COXINHA_ID), "quantidade": 2}],
        },
        headers=_headers_barraca(BARRACA_01_ID),
    )
    assert resp.status_code == 503
    assert "Retry-After" in resp.headers


async def test_alocar_cota_rejeita_admin_com_403(client: AsyncClient) -> None:
    resp = await client.post(
        "/estoque/cotas/alocar",
        json={
            "terminal_id": str(uuid.uuid4()),
            "itens": [{"item_id": str(COXINHA_ID), "quantidade": 2}],
        },
        headers=_headers_admin(),
    )
    assert resp.status_code == 403


async def test_listar_e_devolver_cotas_terminal(
    client: AsyncClient,
    mock_estoque_ok: EstoqueClient,
) -> None:
    terminal_id = uuid.uuid4()
    expira_futuro = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    mock_estoque_ok.listar_cotas_barraca = AsyncMock(
        return_value=ListarCotasResult(
            sucesso=True,
            cotas=[
                CotaTerminalResult(
                    item_id=COXINHA_ID,
                    terminal_id=terminal_id,
                    quantidade_alocada=8,
                    expira_em=expira_futuro,
                )
            ],
        )
    )

    resp_list = await client.get(
        f"/estoque/cotas/{terminal_id}",
        headers=_headers_barraca(BARRACA_01_ID),
    )
    assert resp_list.status_code == 200
    cotas = resp_list.json()["cotas"]
    assert len(cotas) == 1
    assert cotas[0]["item_nome"] == "Coxinha"
    assert cotas[0]["expirada"] is False

    resp_devolver = await client.post(
        "/estoque/cotas/devolver",
        json={"terminal_id": str(terminal_id), "itens": []},
        headers=_headers_barraca(BARRACA_01_ID),
    )
    assert resp_devolver.status_code == 200
    assert resp_devolver.json()["status"] == "CONFIRMADO"
    assert mock_estoque_ok.devolver_ou_revogar_cota.call_args.kwargs["motivo"] == "DEVOLUCAO_VOLUNTARIA"
    assert mock_estoque_ok.devolver_ou_revogar_cota.call_args.kwargs["barraca_id"] == BARRACA_01_ID


# ---------------------------------------------------------------------------
# Sincronização offline em lote: POST /pedidos/sincronizar-offline
# ---------------------------------------------------------------------------


async def test_sincronizar_offline_lote_e_idempotencia_em_reenvios(
    client: AsyncClient,
    db_session,
    mock_estoque_ok: EstoqueClient,
    mock_sqs,
) -> None:
    terminal_id = uuid.uuid4()
    venda_1_id = uuid.uuid4()
    venda_2_id = uuid.uuid4()
    ts_offline = "2026-11-29T14:20:00Z"

    payload = {
        "terminal_id": str(terminal_id),
        "vendas": [
            {
                "pedido_id": str(venda_1_id),
                "criado_em_offline": ts_offline,
                "itens": [{"item_id": str(COXINHA_ID), "quantidade": 2, "preco_unitario": "5.50"}],
            },
            {
                "pedido_id": str(venda_2_id),
                "criado_em_offline": ts_offline,
                "itens": [{"item_id": str(PASTEL_ID), "quantidade": 1, "preco_unitario": "7.00"}],
            },
        ],
        "devolver_cota_restante": False,
    }
    headers = _headers_barraca(BARRACA_01_ID)

    # 1ª sincronização: grava os dois pedidos e chama ConfirmarConsumoCota 2x
    resp_1 = await client.post("/pedidos/sincronizar-offline", json=payload, headers=headers)
    assert resp_1.status_code == 200
    data_1 = resp_1.json()
    assert [r["status"] for r in data_1["resultados"]] == ["SINCRONIZADO", "SINCRONIZADO"]
    assert mock_estoque_ok.confirmar_consumo_cota.await_count == 2

    await aguardar_publicacoes()
    assert mock_sqs.publish_pedido_criado.call_count == 2

    # Verifica persistência exata do pedido_id, barraca_id e terminal_id
    pedido_1 = await db_session.get(Pedido, venda_1_id)
    assert pedido_1 is not None
    assert pedido_1.barraca_id == BARRACA_01_ID
    assert pedido_1.terminal_id == terminal_id

    # 2ª e 3ª sincronizações idênticas: 100% idempotentes, sem novos débitos nem eventos
    for _ in range(2):
        resp_retry = await client.post(
            "/pedidos/sincronizar-offline", json=payload, headers=headers
        )
        assert resp_retry.status_code == 200
        assert [r["status"] for r in resp_retry.json()["resultados"]] == [
            "SINCRONIZADO_ANTERIORMENTE",
            "SINCRONIZADO_ANTERIORMENTE",
        ]

    total_pedidos = await db_session.scalar(select(func.count()).select_from(Pedido))
    assert total_pedidos == 2
    assert mock_estoque_ok.confirmar_consumo_cota.await_count == 2
    assert mock_sqs.publish_pedido_criado.call_count == 2


async def test_sincronizar_offline_isola_falha_de_cota_insuficiente_e_devolve_restante(
    client: AsyncClient,
    mock_estoque_ok: EstoqueClient,
) -> None:
    terminal_id = uuid.uuid4()
    venda_ok = uuid.uuid4()
    venda_sem_cota = uuid.uuid4()
    expira = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()

    mock_estoque_ok.confirmar_consumo_cota = AsyncMock(
        side_effect=[
            ConsumoCotaResult(
                sucesso=True,
                status=StatusCota.CONFIRMADO,
                mensagem="OK",
                ja_processado=False,
                cotas=[
                    CotaTerminalResult(
                        item_id=COXINHA_ID,
                        terminal_id=terminal_id,
                        quantidade_alocada=1,
                        expira_em=expira,
                    )
                ],
            ),
            ConsumoCotaResult(
                sucesso=False,
                status=StatusCota.COTA_INSUFICIENTE,
                mensagem="Cota insuficiente para o item",
            ),
        ]
    )
    mock_estoque_ok.devolver_ou_revogar_cota = AsyncMock(
        return_value=DevolverCotaResult(
            sucesso=True,
            status=StatusCota.CONFIRMADO,
            mensagem="Saldo restante devolvido",
            cotas=[],
        )
    )

    resp = await client.post(
        "/pedidos/sincronizar-offline",
        json={
            "terminal_id": str(terminal_id),
            "vendas": [
                {
                    "pedido_id": str(venda_ok),
                    "criado_em_offline": "2026-11-29T14:20:00Z",
                    "itens": [{"item_id": str(COXINHA_ID), "quantidade": 1, "preco_unitario": "5.50"}],
                },
                {
                    "pedido_id": str(venda_sem_cota),
                    "criado_em_offline": "2026-11-29T14:21:00Z",
                    "itens": [{"item_id": str(COXINHA_ID), "quantidade": 5, "preco_unitario": "5.50"}],
                },
            ],
            "devolver_cota_restante": True,
        },
        headers=_headers_barraca(BARRACA_01_ID),
    )

    assert resp.status_code == 200
    body = resp.json()
    assert [r["status"] for r in body["resultados"]] == [
        "SINCRONIZADO",
        "ERRO_COTA_INSUFICIENTE",
    ]
    assert body["cotas"] == []
    mock_estoque_ok.devolver_ou_revogar_cota.assert_awaited_once()
    assert mock_estoque_ok.devolver_ou_revogar_cota.call_args.kwargs["motivo"] == "DEVOLUCAO_VOLUNTARIA"


async def test_sincronizar_offline_circuito_aberto_retorna_503(
    client: AsyncClient,
    mock_estoque_ok: EstoqueClient,
) -> None:
    mock_estoque_ok.confirmar_consumo_cota = AsyncMock(
        return_value=ConsumoCotaResult(
            sucesso=False,
            status=StatusCota.INDISPONIVEL,
            mensagem="Circuito aberto",
        )
    )

    resp = await client.post(
        "/pedidos/sincronizar-offline",
        json={
            "terminal_id": str(uuid.uuid4()),
            "vendas": [
                {
                    "pedido_id": str(uuid.uuid4()),
                    "criado_em_offline": "2026-11-29T14:20:00Z",
                    "itens": [{"item_id": str(COXINHA_ID), "quantidade": 1, "preco_unitario": "5.50"}],
                }
            ],
        },
        headers=_headers_barraca(BARRACA_01_ID),
    )
    assert resp.status_code == 503
    assert "Retry-After" in resp.headers


async def test_sincronizar_offline_isolamento_entre_barracas(
    client: AsyncClient,
) -> None:
    pedido_id = uuid.uuid4()
    payload = {
        "terminal_id": str(uuid.uuid4()),
        "vendas": [
            {
                "pedido_id": str(pedido_id),
                "criado_em_offline": "2026-11-29T14:20:00Z",
                "itens": [{"item_id": str(COXINHA_ID), "quantidade": 1, "preco_unitario": "5.50"}],
            }
        ],
    }

    r1 = await client.post(
        "/pedidos/sincronizar-offline", json=payload, headers=_headers_barraca(BARRACA_01_ID)
    )
    assert r1.status_code == 200
    assert r1.json()["resultados"][0]["status"] == "SINCRONIZADO"

    # Outra barraca tentando colidir no mesmo pedido_id recebe ERRO (sem vazamento)
    r2 = await client.post(
        "/pedidos/sincronizar-offline", json=payload, headers=_headers_barraca(BARRACA_02_ID)
    )
    assert r2.status_code == 200
    assert r2.json()["resultados"][0]["status"] == "ERRO"


# ---------------------------------------------------------------------------
# Rotas administrativas (Escrow Recovery — ADMIN vs BARRACA)
# ---------------------------------------------------------------------------


async def test_admin_listar_e_revogar_cotas_da_barraca(
    client: AsyncClient,
    mock_estoque_ok: EstoqueClient,
) -> None:
    terminal_perdido = uuid.uuid4()
    expira_passado = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
    mock_estoque_ok.listar_cotas_barraca = AsyncMock(
        return_value=ListarCotasResult(
            sucesso=True,
            cotas=[
                CotaTerminalResult(
                    item_id=COXINHA_ID,
                    terminal_id=terminal_perdido,
                    quantidade_alocada=6,
                    expira_em=expira_passado,
                )
            ],
        )
    )

    resp_list = await client.get(
        f"/admin/barracas/{BARRACA_01_ID}/cotas",
        headers=_headers_admin(),
    )
    assert resp_list.status_code == 200
    cotas = resp_list.json()["cotas"]
    assert len(cotas) == 1
    assert cotas[0]["item_nome"] == "Coxinha"
    assert cotas[0]["terminal_id"] == str(terminal_perdido)
    assert cotas[0]["expirada"] is True

    resp_revogar = await client.post(
        f"/admin/barracas/{BARRACA_01_ID}/cotas/{terminal_perdido}/revogar",
        headers=_headers_admin(),
    )
    assert resp_revogar.status_code == 200
    assert resp_revogar.json()["sucesso"] is True
    kwargs = mock_estoque_ok.devolver_ou_revogar_cota.call_args.kwargs
    assert kwargs["barraca_id"] == BARRACA_01_ID
    assert kwargs["terminal_id"] == terminal_perdido
    assert kwargs["motivo"] == "REVOGACAO_ADMIN"
    assert kwargs["itens"] == []


async def test_rotas_admin_negam_acesso_para_role_barraca(client: AsyncClient) -> None:
    terminal_id = uuid.uuid4()
    headers = _headers_barraca(BARRACA_01_ID)

    r_list = await client.get(f"/admin/barracas/{BARRACA_01_ID}/cotas", headers=headers)
    assert r_list.status_code == 403

    r_revogar = await client.post(
        f"/admin/barracas/{BARRACA_01_ID}/cotas/{terminal_id}/revogar",
        headers=headers,
    )
    assert r_revogar.status_code == 403


async def test_devolver_cota_parcial_repassa_itens_especificos(
    client: AsyncClient,
    mock_estoque_ok: EstoqueClient,
) -> None:
    """Operador BARRACA pode devolver apenas itens e quantidades específicos."""
    terminal_id = uuid.uuid4()
    resp = await client.post(
        "/estoque/cotas/devolver",
        json={
            "terminal_id": str(terminal_id),
            "itens": [{"item_id": str(COXINHA_ID), "quantidade": 3}],
        },
        headers=_headers_barraca(BARRACA_01_ID),
    )
    assert resp.status_code == 200
    assert resp.json()["sucesso"] is True
    kwargs = mock_estoque_ok.devolver_ou_revogar_cota.call_args.kwargs
    assert kwargs["barraca_id"] == BARRACA_01_ID
    assert kwargs["terminal_id"] == terminal_id
    assert kwargs["motivo"] == "DEVOLUCAO_VOLUNTARIA"
    assert kwargs["itens"] == [(COXINHA_ID, 3)]


async def test_admin_revogar_cota_parcial_repassa_item_especifico(
    client: AsyncClient,
    mock_estoque_ok: EstoqueClient,
    mock_audit,
) -> None:
    """ADMIN pode revogar apenas o item/quantidade selecionado sem zerar demais cotas."""
    terminal_id = uuid.uuid4()
    resp = await client.post(
        f"/admin/barracas/{BARRACA_01_ID}/cotas/{terminal_id}/revogar",
        json={"itens": [{"item_id": str(COXINHA_ID), "quantidade": 4}]},
        headers=_headers_admin(),
    )
    assert resp.status_code == 200
    assert resp.json()["sucesso"] is True
    kwargs = mock_estoque_ok.devolver_ou_revogar_cota.call_args.kwargs
    assert kwargs["barraca_id"] == BARRACA_01_ID
    assert kwargs["terminal_id"] == terminal_id
    assert kwargs["motivo"] == "REVOGACAO_ADMIN"
    assert kwargs["itens"] == [(COXINHA_ID, 4)]

    assert mock_audit.agendar_evento.call_count == 1
    audit_kwargs = mock_audit.agendar_evento.call_args.kwargs
    assert audit_kwargs["acao"] == "COTA_REVOGADA_ADMIN"
    assert audit_kwargs["detalhes"]["parcial"] is True
    assert audit_kwargs["detalhes"]["itens"] == [
        {"item_id": str(COXINHA_ID), "quantidade": 4}
    ]


async def test_admin_revogar_cota_sem_body_mantem_retrocompatibilidade(
    client: AsyncClient,
    mock_estoque_ok: EstoqueClient,
    mock_audit,
) -> None:
    """POST .../revogar sem body revoga todas as cotas do terminal (retrocompatível)."""
    terminal_id = uuid.uuid4()
    resp = await client.post(
        f"/admin/barracas/{BARRACA_01_ID}/cotas/{terminal_id}/revogar",
        headers=_headers_admin(),
    )
    assert resp.status_code == 200
    assert resp.json()["sucesso"] is True
    kwargs = mock_estoque_ok.devolver_ou_revogar_cota.call_args.kwargs
    assert kwargs["itens"] == []
    assert kwargs["motivo"] == "REVOGACAO_ADMIN"

    assert mock_audit.agendar_evento.call_count == 1
    detalhes = mock_audit.agendar_evento.call_args.kwargs["detalhes"]
    assert detalhes["parcial"] is False
    assert detalhes["itens"] == []


async def test_admin_revogar_cota_rejeita_itens_duplicados(
    client: AsyncClient,
    mock_estoque_ok: EstoqueClient,
) -> None:
    terminal_id = uuid.uuid4()
    resp = await client.post(
        f"/admin/barracas/{BARRACA_01_ID}/cotas/{terminal_id}/revogar",
        json={
            "itens": [
                {"item_id": str(COXINHA_ID), "quantidade": 2},
                {"item_id": str(COXINHA_ID), "quantidade": 1},
            ]
        },
        headers=_headers_admin(),
    )
    assert resp.status_code == 422
    mock_estoque_ok.devolver_ou_revogar_cota.assert_not_awaited()


# ---------------------------------------------------------------------------
# Regressões do review do PR #70 (cancelamento offline, lote vazio, gates)
# ---------------------------------------------------------------------------


async def test_cancelar_pedido_offline_retorna_409_sem_chamar_release_reserva(
    client: AsyncClient,
    db_session,
    mock_estoque_ok: EstoqueClient,
) -> None:
    """Venda sincronizada offline não pode ser cancelada via ReleaseReserva (review PR #70)."""
    vendedor_id = uuid.uuid4()
    terminal_id = uuid.uuid4()
    pedido_id = uuid.uuid4()
    headers = _headers_barraca(BARRACA_01_ID, vendedor_id=vendedor_id)

    sync_resp = await client.post(
        "/pedidos/sincronizar-offline",
        json={
            "terminal_id": str(terminal_id),
            "vendas": [
                {
                    "pedido_id": str(pedido_id),
                    "criado_em_offline": "2026-11-29T14:20:00Z",
                    "itens": [
                        {"item_id": str(COXINHA_ID), "quantidade": 2, "preco_unitario": "5.50"}
                    ],
                }
            ],
        },
        headers=headers,
    )
    assert sync_resp.status_code == 200
    assert sync_resp.json()["resultados"][0]["status"] == "SINCRONIZADO"

    cancel_resp = await client.patch(f"/pedidos/{pedido_id}/cancelar", headers=headers)
    assert cancel_resp.status_code == 409
    assert "offline" in cancel_resp.json()["detail"].lower()
    mock_estoque_ok.release_reserva.assert_not_awaited()

    pedido = await db_session.get(Pedido, pedido_id)
    assert pedido is not None
    assert pedido.status == StatusPedido.CONFIRMADO


async def test_sincronizar_offline_lote_vazio_sem_devolucao_retorna_422(
    client: AsyncClient,
) -> None:
    resp = await client.post(
        "/pedidos/sincronizar-offline",
        json={
            "terminal_id": str(uuid.uuid4()),
            "vendas": [],
            "devolver_cota_restante": False,
        },
        headers=_headers_barraca(BARRACA_01_ID),
    )
    assert resp.status_code == 422


async def test_produtos_sem_token_retorna_401_por_padrao_e_respeita_flag_demo(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "permitir_catalogo_publico_demo", False)
    assert (await client.get("/produtos")).status_code == 401
    assert (await client.get(f"/produtos/{COXINHA_ID}")).status_code == 401

    monkeypatch.setattr(settings, "permitir_catalogo_publico_demo", True)
    resp = await client.get("/produtos")
    assert resp.status_code == 200
    assert len(resp.json()) == 4
    assert all(p["barraca_id"] == str(BARRACA_01_ID) for p in resp.json())


async def test_jwt_barraca_sem_barraca_id_exige_flag_dev_tokens(
    client: AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token_legado = make_test_token(role="BARRACA", incluir_barraca_id=False)
    headers = {"Authorization": f"Bearer {token_legado}"}

    monkeypatch.setattr(settings, "permitir_dev_tokens", False)
    assert (await client.get("/produtos", headers=headers)).status_code == 401

    monkeypatch.setattr(settings, "permitir_dev_tokens", True)
    resp = await client.get("/produtos", headers=headers)
    assert resp.status_code == 200
    assert len(resp.json()) == 4


async def test_sincronizar_offline_aplica_preco_autoritativo_do_catalogo(
    client: AsyncClient,
    db_session,
    mock_sqs,
) -> None:
    """Venda offline com preco_unitario adulterado persiste e publica preço do catálogo."""
    from decimal import Decimal

    venda_id = uuid.uuid4()
    payload = {
        "terminal_id": str(uuid.uuid4()),
        "vendas": [
            {
                "pedido_id": str(venda_id),
                "criado_em_offline": datetime.now(timezone.utc).isoformat(),
                "itens": [{"item_id": str(COXINHA_ID), "quantidade": 2, "preco_unitario": "0.01"}],
            }
        ],
        "devolver_cota_restante": False,
    }
    resp = await client.post(
        "/pedidos/sincronizar-offline",
        json=payload,
        headers=_headers_barraca(BARRACA_01_ID),
    )
    assert resp.status_code == 200
    assert resp.json()["resultados"][0]["status"] == "SINCRONIZADO"

    pedido = await db_session.get(Pedido, venda_id)
    assert pedido is not None
    assert pedido.total == Decimal("11.00")

    await aguardar_publicacoes()
    assert mock_sqs.publish_pedido_criado.call_count == 1
    evento_kwargs = mock_sqs.publish_pedido_criado.call_args.kwargs
    assert evento_kwargs["total"] == "11.00"
    assert evento_kwargs["itens"] == [
        {
            "item_id": str(COXINHA_ID),
            "quantidade": 2,
            "preco_unitario": "5.50",
        }
    ]


async def test_sincronizar_offline_rejeita_item_de_outra_barraca(
    client: AsyncClient,
    db_session,
    mock_estoque_ok: EstoqueClient,
    mock_sqs,
) -> None:
    """Venda offline com item de outra barraca deve falhar sem debitar cota nem persistir."""
    venda_id = uuid.uuid4()
    payload = {
        "terminal_id": str(uuid.uuid4()),
        "vendas": [
            {
                "pedido_id": str(venda_id),
                "criado_em_offline": datetime.now(timezone.utc).isoformat(),
                "itens": [
                    {
                        "item_id": str(CACHORRO_QUENTE_ID),
                        "quantidade": 1,
                        "preco_unitario": "9.00",
                    }
                ],
            }
        ],
        "devolver_cota_restante": False,
    }
    resp = await client.post(
        "/pedidos/sincronizar-offline",
        json=payload,
        headers=_headers_barraca(BARRACA_01_ID),
    )
    assert resp.status_code == 200
    resultado = resp.json()["resultados"][0]
    assert resultado["pedido_id"] == str(venda_id)
    assert resultado["status"] == "ERRO"

    mock_estoque_ok.confirmar_consumo_cota.assert_not_awaited()
    await aguardar_publicacoes()
    mock_sqs.publish_pedido_criado.assert_not_called()
    assert await db_session.get(Pedido, venda_id) is None
