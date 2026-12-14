"""Cliente HTTP leve para validar o vínculo de barracas pertencentes a uma LOJA."""

from __future__ import annotations

import logging
import uuid

import httpx
from fastapi import HTTPException, status

from app.config import settings

logger = logging.getLogger(__name__)


class LojaClient:
    """Consulta o `servico-autenticacao` para obter as barracas do operador `LOJA`."""

    def __init__(
        self,
        *,
        base_url: str | None = None,
        timeout_segundos: float = 3.0,
    ) -> None:
        self._base_url = (base_url or settings.auth_service_url).rstrip("/")
        self._timeout = timeout_segundos

    async def listar_barracas_autorizadas(self, authorization_header: str) -> set[uuid.UUID]:
        """Retorna os UUIDs de barracas pertencentes à loja do JWT informado."""
        if not authorization_header:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Token de autorização ausente",
            )
        url = f"{self._base_url}/auth/loja/barracas"
        try:
            async with httpx.AsyncClient(timeout=self._timeout) as client:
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
