"""Fonte única em Python dos itens padrão de demonstração (espelha `scripts/seed_dev.sql`).

Reset exclusivamente de demonstração: não registra entradas compensatórias em
`movimentacoes` e deve ser acionado apenas com o sistema ocioso.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import TypedDict

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.cota_terminal import CotaTerminal
from app.models.item import Item
from app.tenancy import BARRACA_01_ID, BARRACA_02_ID


class ItemSeedDemo(TypedDict):
    id: uuid.UUID
    barraca_id: uuid.UUID
    nome: str
    descricao: str
    preco: Decimal
    quantidade_disponivel: int
    quantidade_reservada: int


ITENS_SEED_DEMO: tuple[ItemSeedDemo, ...] = (
    {
        "id": uuid.UUID("11111111-1111-1111-1111-111111111111"),
        "barraca_id": BARRACA_01_ID,
        "nome": "Coxinha",
        "descricao": "Salgado de frango assado",
        "preco": Decimal("5.50"),
        "quantidade_disponivel": 10,
        "quantidade_reservada": 0,
    },
    {
        "id": uuid.UUID("22222222-2222-2222-2222-222222222222"),
        "barraca_id": BARRACA_01_ID,
        "nome": "Pastel de carne",
        "descricao": "Pastel frito na hora",
        "preco": Decimal("7.00"),
        "quantidade_disponivel": 5,
        "quantidade_reservada": 0,
    },
    {
        "id": uuid.UUID("33333333-3333-3333-3333-333333333333"),
        "barraca_id": BARRACA_01_ID,
        "nome": "Refrigerante lata",
        "descricao": "Lata 350ml gelada",
        "preco": Decimal("6.00"),
        "quantidade_disponivel": 20,
        "quantidade_reservada": 0,
    },
    {
        "id": uuid.UUID("44444444-4444-4444-4444-444444444444"),
        "barraca_id": BARRACA_01_ID,
        "nome": "Água mineral",
        "descricao": "Garrafa 500ml — estoque unitário para o teste de concorrência",
        "preco": Decimal("3.00"),
        "quantidade_disponivel": 1,
        "quantidade_reservada": 0,
    },
    # Barraca 02 — tenant independente para a demonstração de isolamento.
    {
        "id": uuid.UUID("55555555-5555-5555-5555-555555555555"),
        "barraca_id": BARRACA_02_ID,
        "nome": "Cachorro quente",
        "descricao": "Completo na chapa",
        "preco": Decimal("10.00"),
        "quantidade_disponivel": 18,
        "quantidade_reservada": 0,
    },
    {
        "id": uuid.UUID("66666666-6666-6666-6666-666666666666"),
        "barraca_id": BARRACA_02_ID,
        "nome": "Suco natural",
        "descricao": "Copo 400ml",
        "preco": Decimal("6.50"),
        "quantidade_disponivel": 12,
        "quantidade_reservada": 0,
    },
)


def listar_itens_seed_demo(barraca_id: uuid.UUID | None = None) -> tuple[ItemSeedDemo, ...]:
    """Retorna os itens do seed de demonstração (filtrados por barraca quando informado)."""
    if barraca_id is None:
        return ITENS_SEED_DEMO
    return tuple(dados for dados in ITENS_SEED_DEMO if dados["barraca_id"] == barraca_id)


async def executar_reestoque_demo(
    session: AsyncSession,
    *,
    barraca_id: uuid.UUID | None = None,
    commit: bool = True,
) -> int:
    """Restaura os saldos iniciais dos itens de demonstração de forma idempotente.

    Reset de demonstração (não é auditoria): sobrescreve saldos na tabela `itens`
    e remove cotas ativas associadas sem alterar o ledger `movimentacoes`.
    """
    itens_alvo = listar_itens_seed_demo(barraca_id)
    if not itens_alvo:
        return 0

    ids_demo = [dados["id"] for dados in itens_alvo]
    await session.execute(delete(CotaTerminal).where(CotaTerminal.item_id.in_(ids_demo)))

    for dados in itens_alvo:
        existente = await session.get(Item, dados["id"])
        if existente is None:
            session.add(Item(**dados))
        else:
            existente.barraca_id = dados["barraca_id"]
            existente.nome = dados["nome"]
            existente.descricao = dados["descricao"]
            existente.preco = dados["preco"]
            existente.quantidade_disponivel = dados["quantidade_disponivel"]
            existente.quantidade_reservada = dados["quantidade_reservada"]

    if commit:
        await session.commit()
    return len(itens_alvo)
