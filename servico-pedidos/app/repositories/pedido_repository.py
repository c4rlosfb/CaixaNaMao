"""Repositório de pedidos — queries SQLAlchemy isoladas da lógica de negócio."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.enums import StatusPedido
from app.models.pedido import ItemPedido, Pedido
from app.schemas.pedido import ItemPedidoCreate
from app.tenancy import BARRACA_PADRAO_ID


class PedidoRepository:
    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def create(
        self,
        vendedor_id: uuid.UUID,
        itens: list[ItemPedidoCreate],
        total: Decimal,
        pedido_id: uuid.UUID | None = None,
        barraca_id: uuid.UUID = BARRACA_PADRAO_ID,
        terminal_id: uuid.UUID | None = None,
        criado_em: datetime | None = None,
    ) -> Pedido:
        """Insere o pedido (sem commit — o commit é responsabilidade do serviço).

        `pedido_id` é informado quando vem de uma `Idempotency-Key` do cliente ou
        de uma venda offline gerada no PWA, para garantir idempotência em retries.
        """
        kwargs: dict = {
            "id": pedido_id or uuid.uuid4(),
            "vendedor_id": vendedor_id,
            "barraca_id": barraca_id,
            "terminal_id": terminal_id,
            "status": StatusPedido.CONFIRMADO,
            "total": total,
        }
        if criado_em is not None:
            kwargs["criado_em"] = criado_em

        pedido = Pedido(**kwargs)
        pedido.itens = [
            ItemPedido(
                item_id=item.item_id,
                quantidade=item.quantidade,
                preco_unitario=item.preco_unitario,
            )
            for item in itens
        ]
        self._db.add(pedido)
        await self._db.flush()  # obtém o ID sem commitar
        await self._db.refresh(pedido, ["itens"])
        return pedido

    async def get_by_id(self, pedido_id: uuid.UUID) -> Pedido | None:
        result = await self._db.execute(
            select(Pedido)
            .options(selectinload(Pedido.itens))
            .where(Pedido.id == pedido_id)
        )
        return result.scalar_one_or_none()

    async def list_by_vendedor(
        self,
        vendedor_id: uuid.UUID,
        limit: int = 20,
        offset: int = 0,
        barraca_id: uuid.UUID | None = None,
    ) -> tuple[int, list[Pedido]]:
        base_query = select(Pedido).where(Pedido.vendedor_id == vendedor_id)
        if barraca_id is not None:
            base_query = base_query.where(Pedido.barraca_id == barraca_id)

        count_result = await self._db.execute(
            select(func.count()).select_from(base_query.subquery())
        )
        total = count_result.scalar_one()

        pedidos_result = await self._db.execute(
            base_query
            .options(selectinload(Pedido.itens))
            .order_by(Pedido.criado_em.desc())
            .limit(limit)
            .offset(offset)
        )
        return total, list(pedidos_result.scalars().all())

    async def list_by_barraca(
        self,
        barraca_id: uuid.UUID,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[int, list[Pedido]]:
        base_query = select(Pedido).where(Pedido.barraca_id == barraca_id)

        count_result = await self._db.execute(
            select(func.count()).select_from(base_query.subquery())
        )
        total = count_result.scalar_one()

        pedidos_result = await self._db.execute(
            base_query
            .options(selectinload(Pedido.itens))
            .order_by(Pedido.criado_em.desc())
            .limit(limit)
            .offset(offset)
        )
        return total, list(pedidos_result.scalars().all())

    async def update_status(self, pedido: Pedido, status: StatusPedido) -> Pedido:
        pedido.status = status
        await self._db.flush()
        return pedido
