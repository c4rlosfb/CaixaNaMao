"""Preflight CORS do servico-pedidos para o PWA (Sprint 4 — issue #18).

O PWA envia `X-Terminal-ID` (escrow por terminal) e `Idempotency-Key` (sync em
lote) em chamadas de escrita. Sem esses headers na allowlist do CORS, o
preflight responde 400 ("Disallowed CORS headers") e a requisição nem sai do
navegador.
"""

from __future__ import annotations

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from app.config import Settings
from app.main import aplicar_cors

pytestmark = pytest.mark.asyncio


async def test_preflight_cors_aceita_headers_do_pwa(client: AsyncClient) -> None:
    resposta = await client.options(
        "/produtos",
        headers={
            "Origin": "https://pwa.exemplo.com",
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": (
                "authorization,content-type,x-correlation-id,x-terminal-id,idempotency-key"
            ),
        },
    )

    assert resposta.status_code == 200
    permitidos = resposta.headers["access-control-allow-headers"].lower()
    assert "x-terminal-id" in permitidos
    assert "idempotency-key" in permitidos


async def test_preflight_cors_respeita_origens_permitidas_e_nega_demais() -> None:
    """CORS_ALLOWED_ORIGINS restringe o preflight às origens configuradas (review PR #70)."""
    cfg = Settings(
        cors_allowed_origins="https://caixanamao.duckdns.org, https://localhost:8443"
    )
    app_restrito = FastAPI()
    aplicar_cors(app_restrito, allow_origins=cfg.cors_origins_list)

    @app_restrito.get("/produtos")
    async def _produtos() -> list[dict]:
        return []

    async with AsyncClient(
        transport=ASGITransport(app=app_restrito), base_url="http://testserver"
    ) as ac:
        ok = await ac.options(
            "/produtos",
            headers={
                "Origin": "https://caixanamao.duckdns.org",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": (
                    "authorization,x-terminal-id,idempotency-key,x-correlation-id"
                ),
            },
        )
        assert ok.status_code == 200
        assert ok.headers["access-control-allow-origin"] == "https://caixanamao.duckdns.org"

        negado = await ac.options(
            "/produtos",
            headers={
                "Origin": "https://origem-nao-autorizada.exemplo",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization",
            },
        )
        assert negado.status_code == 400
        assert "access-control-allow-origin" not in negado.headers
