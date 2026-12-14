"""Cliente HTTP leve para validar o vínculo de barracas pertencentes a uma LOJA."""

from __future__ import annotations

import logging
import uuid

import httpx
from fastapi import HTTPException, status

from app.config import settings

logger = logging.getLogger(__name__)


class LojaClient:
    """Consulta o `servico-autenticacao` para obter as barracas do operador `LOJA`.

    Reutiliza um `httpx.AsyncClient` persistente (keep-alive) para reduzir
    latência de handshake TCP em chamadas consecutivas.
    """

    def __init__(
        self,
        *,
        base_url: str | None = None,
        timeout_segundos: float = 3.0,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = (base_url or settings.auth_service_url).rstrip("/")
        self._timeout = timeout_segundos
        self._external_client = http_client
        self._owned_client: httpx.AsyncClient | None = None

    def _obter_http_client(self) -> httpx.AsyncClient:
        if self._external_client is not None:
            return self._external_client
        if self._owned_client is None or self._owned_client.is_closed:
            self._owned_client = httpx.AsyncClient(timeout=self._timeout)
        return self._owned_client

    async def close(self) -> None:
        """Fecha o cliente HTTP próprio (chamado no shutdown do lifespan)."""
        if self._owned_client is not None and not self._owned_client.is_closed:
            await self._owned_client.aclose()
            self._owned_client = None

    async def listar_barracas_autorizadas(self, authorization_header: str) -> set[uuid.UUID]:
        """Retorna os UUIDs de barracas pertencentes à loja do JWT informado."""
        if not authorization_header:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token de autorização ausente",
            )
        url = f"{self._base_url}/auth/loja/barracas"
        try:
            client = self._obter_http_client()
            resp = await client.get(url, headers={"Authorization": authorization_header})
        except httpx.HTTPError as exc:
            logger.warning("Falha ao consultar barracas da loja no auth (%s): %s", url, exc)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Serviço de autenticação indisponível para validar escopo da loja",
            ) from exc

        if resp.status_code in (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN):
            raise HTTPException(
                status_code=resp.status_code,
                detail="Operador LOJA sem permissão para consultar barracas",
            )
        if resp.status_code != status.HTTP_200_OK:
            logger.warning("Auth retornou HTTP %s ao listar barracas da loja", resp.status_code)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Falha ao validar barracas da loja no serviço de autenticação",
            )

        dados = resp.json()
        if not isinstance(dados, list):
            return set()
        ids: set[uuid.UUID] = set()
        for item in dados:
            if isinstance(item, dict) and item.get("id"):
                try:
                    ids.add(uuid.UUID(str(item["id"])))
                except ValueError:
                    continue
        return ids


_loja_client: LojaClient | None = None


def get_loja_client() -> LojaClient:
    """Dependência FastAPI para injeção (e fácil override em testes)."""
    global _loja_client
    if _loja_client is None:
        _loja_client = LojaClient()
    return _loja_client
