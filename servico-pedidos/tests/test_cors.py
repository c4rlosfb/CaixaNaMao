"""Preflight CORS do servico-pedidos para o PWA (Sprint 4 — issue #18).

O PWA envia `X-Terminal-ID` (escrow por terminal) e `Idempotency-Key` (sync em
lote) em chamadas de escrita. Sem esses headers na allowlist do CORS, o
preflight responde 400 ("Disallowed CORS headers") e a requisição nem sai do
navegador.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient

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
