"""Verificação da borda HTTPS do PWA (Sprint 4 — issue #18).

A suíte é **opt-in**: só roda quando `TLS_EDGE_URL` aponta para uma borda TLS já
no ar (local ou EC2). Sem a variável, os testes são pulados — como o resto de
`tests/integracao`, a suíte nunca falha por ambiente ausente nem finge validar.

Como rodar
----------
    bash scripts/gerar_certificado_tls.sh
    docker compose -f docker-compose.yml -f docker-compose.tls.yml up -d --build
    TLS_EDGE_URL=https://localhost:8443 \
    TLS_EDGE_HTTP_URL=http://localhost:8080 \
    TLS_EDGE_INSECURE=1 pytest tests/integracao/test_tls_edge.py -v

Variáveis:

| Variável | Default | Para que serve |
|---|---|---|
| `TLS_EDGE_URL` | *(sem default — habilita a suíte)* | borda HTTPS (ex.: `https://localhost:8443`) |
| `TLS_EDGE_HTTP_URL` | derivada (porta 8080) | listener HTTP que deve redirecionar |
| `TLS_EDGE_INSECURE` | `1` para localhost, `0` fora | aceita certificado autoassinado |
| `TLS_EDGE_ORIGIN` | igual a `TLS_EDGE_URL` | origem do preflight CORS |
"""

from __future__ import annotations

import os
import socket
import ssl
from urllib.parse import urlparse

import httpx
import pytest

URL = os.environ.get("TLS_EDGE_URL", "").rstrip("/")

if not URL:
    pytestmark = pytest.mark.skipif(
        True,
        reason=(
            "borda TLS nao configurada. Suba com "
            "`docker compose -f docker-compose.yml -f docker-compose.tls.yml up -d` "
            "e exporte TLS_EDGE_URL=https://localhost:8443."
        ),
    )

HOST = urlparse(URL).hostname or "localhost"
PORT = urlparse(URL).port or 443
HTTP_URL = os.environ.get("TLS_EDGE_HTTP_URL", f"http://{HOST}:8080").rstrip("/")
ORIGIN = os.environ.get("TLS_EDGE_ORIGIN", URL)
INSECURE_DEFAULT = "1" if HOST in {"localhost", "127.0.0.1"} else "0"
INSECURE = os.environ.get("TLS_EDGE_INSECURE", INSECURE_DEFAULT) == "1"


def _cliente(**kwargs) -> httpx.Client:
    return httpx.Client(verify=not INSECURE, timeout=10, follow_redirects=False, **kwargs)


def test_http_redireciona_para_https() -> None:
    with _cliente() as client:
        resposta = client.get(f"{HTTP_URL}/")
    assert resposta.status_code in (301, 308), "HTTP puro deve redirecionar para HTTPS"
    assert resposta.headers["location"].startswith("https://")


def test_cabecalhos_de_seguranca() -> None:
    with _cliente() as client:
        resposta = client.get(f"{URL}/")
    assert resposta.status_code == 200
    headers = resposta.headers
    assert headers.get("strict-transport-security", "").startswith("max-age=")
    assert headers.get("x-content-type-options") == "nosniff"
    assert headers.get("x-frame-options") == "DENY"


def test_pwa_e_service_worker_servidos_por_https() -> None:
    with _cliente() as client:
        index = client.get(f"{URL}/")
        sw = client.get(f"{URL}/sw.js")
        manifest = client.get(f"{URL}/manifest.json")
    assert index.status_code == 200
    assert "<title>" in index.text.lower() or "caixanamao" in index.text.lower()
    assert sw.status_code == 200
    assert "javascript" in sw.headers.get("content-type", "").lower()
    assert "CACHE_NAME" in sw.text, "sw.js servido nao parece ser o Service Worker do PWA"
    assert manifest.status_code == 200


def test_health_e_login_trafegam_por_https() -> None:
    with _cliente() as client:
        health = client.get(f"{URL}/health")
        login = client.post(
            f"{URL}/auth/login",
            json={"login": "__verificacao_tls__", "senha": "__invalida__"},
        )
    assert health.status_code == 200
    # credencial inválida: 401 (ou 422) prova que o caminho /auth chegou ao serviço por TLS.
    assert login.status_code in (400, 401, 403, 422)


def test_preflight_cors_por_https() -> None:
    with _cliente() as client:
        resposta = client.options(
            f"{URL}/auth/login",
            headers={
                "Origin": ORIGIN,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": (
                    "Authorization,Content-Type,X-Correlation-ID,Idempotency-Key,X-Terminal-ID"
                ),
            },
        )
    assert resposta.status_code in (200, 204)
    assert resposta.headers.get("access-control-allow-origin") in {ORIGIN, "*"}


def test_versao_minima_de_tls() -> None:
    contexto = ssl.create_default_context()
    contexto.check_hostname = False
    contexto.verify_mode = ssl.CERT_NONE
    with socket.create_connection((HOST, PORT), timeout=10) as bruto:
        with contexto.wrap_socket(bruto, server_hostname=HOST) as tls:
            versao = tls.version()
    assert versao in {"TLSv1.2", "TLSv1.3"}, f"versao negociada insegura: {versao}"
