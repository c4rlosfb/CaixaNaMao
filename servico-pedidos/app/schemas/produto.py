"""Schemas Pydantic e catálogo base multi-tenant de produtos para o servico-pedidos.

Define o modelo de resposta de produtos com seus respectivos saldos de estoque
obtidos via gRPC, além do catálogo inicial alinhado com `scripts/seed_dev.sql`
(Barraca 01 e Barraca 02 — ADR-008).
"""

from __future__ import annotations

import uuid
from decimal import Decimal

from pydantic import BaseModel, Field

from app.tenancy import BARRACA_01_ID, BARRACA_02_ID


class ProdutoResponse(BaseModel):
    id: uuid.UUID
    barraca_id: uuid.UUID = BARRACA_01_ID
    nome: str
    descricao: str
    preco: Decimal = Field(
        gt=0,
        max_digits=12,
        decimal_places=2,
        description="Preço unitário com 2 casas decimais (NUMERIC(12,2))",
    )
    quantidade_disponivel: int = Field(
        ge=0,
        description="Saldo disponível em estoque",
    )
    quantidade_reservada: int = Field(
        ge=0,
        description="Quantidade reservada em estoque",
    )
    estoque_disponivel: bool = Field(
        default=True,
        description="False quando o servico-estoque está inacessível ou o item não existe no banco",
    )

    model_config = {"from_attributes": True}


# Catálogo estático dos 6 produtos base definidos em scripts/seed_dev.sql (2 barracas)
CATALOGO_PRODUTOS: list[dict] = [
    {
        "id": uuid.UUID("11111111-1111-1111-1111-111111111111"),
        "barraca_id": BARRACA_01_ID,
        "nome": "Coxinha",
        "descricao": "Salgado de frango assado",
        "preco": Decimal("5.50"),
    },
    {
        "id": uuid.UUID("22222222-2222-2222-2222-222222222222"),
        "barraca_id": BARRACA_01_ID,
        "nome": "Pastel de carne",
        "descricao": "Pastel frito na hora",
        "preco": Decimal("7.00"),
    },
    {
        "id": uuid.UUID("33333333-3333-3333-3333-333333333333"),
        "barraca_id": BARRACA_01_ID,
        "nome": "Refrigerante lata",
        "descricao": "Lata 350ml gelada",
        "preco": Decimal("6.00"),
    },
    {
        "id": uuid.UUID("44444444-4444-4444-4444-444444444444"),
        "barraca_id": BARRACA_01_ID,
        "nome": "Água mineral",
        "descricao": "Garrafa 500ml — estoque unitário para o teste de concorrência",
        "preco": Decimal("3.00"),
    },
    # Barraca 02 — catálogo independente
    {
        "id": uuid.UUID("55555555-5555-5555-5555-555555555555"),
        "barraca_id": BARRACA_02_ID,
        "nome": "Cachorro quente",
        "descricao": "Completo na chapa",
        "preco": Decimal("10.00"),
    },
    {
        "id": uuid.UUID("66666666-6666-6666-6666-666666666666"),
        "barraca_id": BARRACA_02_ID,
        "nome": "Suco natural",
        "descricao": "Copo 400ml",
        "preco": Decimal("6.50"),
    },
]

CATALOGO_PRODUTOS_MAP: dict[uuid.UUID, dict] = {
    p["id"]: p for p in CATALOGO_PRODUTOS
}


def listar_catalogo_por_barraca(barraca_id: uuid.UUID | None) -> list[dict]:
    """Filtra o catálogo pelo tenant informado (ou retorna todos se None)."""
    if barraca_id is None:
        return list(CATALOGO_PRODUTOS)
    return [p for p in CATALOGO_PRODUTOS if p["barraca_id"] == barraca_id]
