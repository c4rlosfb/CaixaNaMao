"""Fonte única em Python dos itens padrão de demonstração (espelha `scripts/seed_dev.sql`).

Reset exclusivamente de demonstração: não registra entradas compensatórias em
`movimentacoes` e deve ser acionado apenas com o sistema ocioso.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.item import Item


class ItemSeedDemo(TypedDict):
    id: uuid.UUID
    nome: str
    descricao: str
    preco: Decimal
    quantidade_disponivel: int
    quantidade_reservada: int


ITENS_SEED_DEMO: tuple[ItemSeedDemo, ...] = (
    {
        "id": uuid.UUID("11111111-1111-1111-1111-111111111111"),
        "nome": "Coxinha",
        "descricao": "Salgado de frango assado",
        "preco": Decimal("5.50"),
        "quantidade_disponivel": 10,
        "quantidade_reservada": 0,
    },
    {
        "id": uuid.UUID("22222222-2222-2222-2222-222222222222"),
        "nome": "Pastel de carne",
        "descricao": "Pastel frito na hora",
        "preco": Decimal("7.00"),
        "quantidade_disponivel": 5,
        "quantidade_reservada": 0,
    },
    {
        "id": uuid.UUID("33333333-3333-3333-3333-333333333333"),
        "nome": "Refrigerante lata",
        "descricao": "Lata 350ml gelada",
        "preco": Decimal("6.00"),
        "quantidade_disponivel": 20,
        "quantidade_reservada": 0,
    },
    {
        "id": uuid.UUID("44444444-4444-4444-4444-444444444444"),
        "nome": "Água mineral",
        "descricao": "Garrafa 500ml — estoque unitário para o teste de concorrência",
        "preco": Decimal("3.00"),
        "quantidade_disponivel": 1,
        "quantidade_reservada": 0,
    },
)


async def executar_reestoque_demo(session: AsyncSession) -> None:
    """Restaura os saldos iniciais dos itens de demonstração de forma idempotente.

    Reset de demonstração (não é auditoria): sobrescreve saldos na tabela `itens`
    sem alterar o ledger `movimentacoes`. Executar apenas com o sistema ocioso.
    """
    for dados in ITENS_SEED_DEMO:
        existente = await session.get(Item, dados["id"])
        if existente is None:
            session.add(Item(**dados))
        else:
            existente.nome = dados["nome"]
            existente.descricao = dados["descricao"]
            existente.preco = dados["preco"]
            existente.quantidade_disponivel = dados["quantidade_disponivel"]
            existente.quantidade_reservada = dados["quantidade_reservada"]

    await session.commit()
