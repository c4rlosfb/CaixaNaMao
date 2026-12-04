"""Repositório de estoque — operações atômicas sobre `itens` e `movimentacoes`.

Ponto-chave de correção (ADR-004 + review do PR #23, rec. 11): a garantia de
"nunca vender o último item duas vezes" **não** vem do TTL do lock do Redis, e
sim da condição transacional avaliada pelo PostgreSQL na própria escrita:

    UPDATE itens SET ... WHERE id = :item_id AND quantidade_disponivel >= :q

Se a linha não for afetada, a reserva não aconteceu. Isso vale mesmo que o lock
tenha expirado durante a operação (o Redis é otimização de contenção, o banco é
a fonte de verdade).
"""

from __future__ import annotations

import uuid
from datetime import datetime

from sqlalchemy import case, func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.cota_terminal import CotaTerminal
from app.models.enums import TipoMovimentacao
from app.models.item import Item
from app.models.movimentacao import Movimentacao


class EstoqueRepository:
    """Operações de banco usadas pelo serviço de domínio (sem commit implícito)."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    # ------------------------------------------------------------------
    # Leitura
    # ------------------------------------------------------------------
    async def buscar_item(self, item_id: uuid.UUID, barraca_id: uuid.UUID) -> Item | None:
        """Busca um item **do tenant informado** (isolamento multi-tenant)."""
        stmt = select(Item).where(Item.id == item_id, Item.barraca_id == barraca_id)
        return await self._session.scalar(stmt)

    async def buscar_movimentacao(
        self,
        pedido_id: uuid.UUID,
        tipo: TipoMovimentacao,
        item_id: uuid.UUID,
        barraca_id: uuid.UUID,
    ) -> Movimentacao | None:
        """Movimentação de um pedido **para um item específico do tenant**.

        A chave de idempotência é `(pedido_id, item_id, tipo)`: um pedido com
        vários itens registra uma reserva por item, e o retry do mesmo item é o
        que precisa ser detectado. O filtro por `barraca_id` mantém o ledger
        isolado por tenant nas leituras.
        """
        stmt = select(Movimentacao).where(
            Movimentacao.pedido_id == pedido_id,
            Movimentacao.item_id == item_id,
            Movimentacao.tipo == tipo.value,
            Movimentacao.barraca_id == barraca_id,
        )
        return await self._session.scalar(stmt)

    # ------------------------------------------------------------------
    # Escrita atômica (guarda condicional no próprio UPDATE)
    # ------------------------------------------------------------------
    async def reservar_atomico(
        self, item_id: uuid.UUID, quantidade: int, barraca_id: uuid.UUID
    ) -> Item | None:
        """Debita `quantidade` do saldo disponível se (e somente se) houver saldo.

        O `WHERE` inclui `barraca_id`: um pedido de outra barraca não enxerga
        nem altera o item, mesmo conhecendo o UUID.
        """
        stmt = (
            update(Item)
            .where(
                Item.id == item_id,
                Item.barraca_id == barraca_id,
                Item.quantidade_disponivel >= quantidade,
            )
            .values(
                quantidade_disponivel=Item.quantidade_disponivel - quantidade,
                quantidade_reservada=Item.quantidade_reservada + quantidade,
                atualizado_em=func.now(),
            )
            .returning(Item)
        )
        return await self._session.scalar(stmt)

    async def liberar_atomico(
        self, item_id: uuid.UUID, quantidade: int, barraca_id: uuid.UUID
    ) -> Item | None:
        """Devolve `quantidade` ao saldo disponível se houver reserva correspondente."""
        stmt = (
            update(Item)
            .where(
                Item.id == item_id,
                Item.barraca_id == barraca_id,
                Item.quantidade_reservada >= quantidade,
            )
            .values(
                quantidade_disponivel=Item.quantidade_disponivel + quantidade,
                quantidade_reservada=Item.quantidade_reservada - quantidade,
                atualizado_em=func.now(),
            )
            .returning(Item)
        )
        return await self._session.scalar(stmt)

    async def registrar_movimentacao(
        self,
        item_id: uuid.UUID,
        tipo: TipoMovimentacao,
        quantidade: int,
        pedido_id: uuid.UUID,
        barraca_id: uuid.UUID,
    ) -> Movimentacao:
        movimentacao = Movimentacao(
            item_id=item_id,
            tipo=tipo.value,
            quantidade=quantidade,
            pedido_id=pedido_id,
            barraca_id=barraca_id,
        )
        self._session.add(movimentacao)
        await self._session.flush()
        return movimentacao

    # ------------------------------------------------------------------
    # Padrão Escrow — cotas por terminal (ADR-008 / ADR-009 / issue #51)
    # ------------------------------------------------------------------
    async def buscar_movimentacoes_por_pedido(
        self,
        pedido_id: uuid.UUID,
        tipo: TipoMovimentacao,
        barraca_id: uuid.UUID,
    ) -> list[Movimentacao]:
        """Lista movimentações de um `pedido_id`/`request_uuid` no tenant (idempotência)."""
        stmt = (
            select(Movimentacao)
            .where(
                Movimentacao.pedido_id == pedido_id,
                Movimentacao.tipo == tipo.value,
                Movimentacao.barraca_id == barraca_id,
            )
            .order_by(Movimentacao.item_id)
        )
        return list((await self._session.scalars(stmt)).all())

    async def buscar_cota_terminal(
        self,
        barraca_id: uuid.UUID,
        item_id: uuid.UUID,
        terminal_id: uuid.UUID,
    ) -> CotaTerminal | None:
        """Busca a cota de um item específico em um terminal do tenant."""
        stmt = select(CotaTerminal).where(
            CotaTerminal.barraca_id == barraca_id,
            CotaTerminal.item_id == item_id,
            CotaTerminal.terminal_id == terminal_id,
        )
        return await self._session.scalar(stmt)

    async def listar_cotas(
        self,
        barraca_id: uuid.UUID,
        terminal_id: uuid.UUID | None = None,
        *,
        apenas_positivas: bool = True,
    ) -> list[CotaTerminal]:
        """Lista cotas da barraca (opcionalmente filtradas por `terminal_id`)."""
        stmt = select(CotaTerminal).where(CotaTerminal.barraca_id == barraca_id)
        if terminal_id is not None:
            stmt = stmt.where(CotaTerminal.terminal_id == terminal_id)
        if apenas_positivas:
            stmt = stmt.where(CotaTerminal.quantidade_alocada > 0)
        stmt = stmt.order_by(CotaTerminal.terminal_id, CotaTerminal.item_id)
        return list((await self._session.scalars(stmt)).all())

    async def upsert_cota_terminal(
        self,
        *,
        barraca_id: uuid.UUID,
        item_id: uuid.UUID,
        terminal_id: uuid.UUID,
        quantidade: int,
        expira_em: datetime,
    ) -> CotaTerminal:
        """UPSERT atômico em `cotas_terminais` incrementando `quantidade_alocada`."""
        dialect = self._session.get_bind().dialect.name
        insert_fn = pg_insert if dialect == "postgresql" else sqlite_insert
        stmt = (
            insert_fn(CotaTerminal)
            .values(
                id=uuid.uuid4(),
                barraca_id=barraca_id,
                item_id=item_id,
                terminal_id=terminal_id,
                quantidade_alocada=quantidade,
                expira_em=expira_em,
            )
            .on_conflict_do_update(
                index_elements=["barraca_id", "item_id", "terminal_id"],
                set_={
                    "quantidade_alocada": CotaTerminal.quantidade_alocada + quantidade,
                    "expira_em": expira_em,
                    "atualizado_em": func.now(),
                },
            )
        )
        await self._session.execute(stmt)
        await self._session.flush()
        cota = await self.buscar_cota_terminal(barraca_id, item_id, terminal_id)
        assert cota is not None  # pragma: no cover - recém inserida/atualizada
        return cota

    async def consumir_cota_atomico(
        self,
        *,
        barraca_id: uuid.UUID,
        item_id: uuid.UUID,
        terminal_id: uuid.UUID,
        quantidade: int,
    ) -> CotaTerminal | None:
        """Abate `quantidade` da cota do terminal se (e somente se) houver saldo local."""
        stmt = (
            update(CotaTerminal)
            .where(
                CotaTerminal.barraca_id == barraca_id,
                CotaTerminal.item_id == item_id,
                CotaTerminal.terminal_id == terminal_id,
                CotaTerminal.quantidade_alocada >= quantidade,
            )
            .values(
                quantidade_alocada=CotaTerminal.quantidade_alocada - quantidade,
                atualizado_em=func.now(),
            )
            .returning(CotaTerminal)
        )
        return await self._session.scalar(stmt)

    async def abater_reservada_atomico(
        self, item_id: uuid.UUID, quantidade: int, barraca_id: uuid.UUID
    ) -> Item | None:
        """Baixa definitiva de `quantidade_reservada` ao confirmar venda offline (Escrow)."""
        stmt = (
            update(Item)
            .where(Item.id == item_id, Item.barraca_id == barraca_id)
            .values(
                quantidade_reservada=case(
                    (Item.quantidade_reservada >= quantidade, Item.quantidade_reservada - quantidade),
                    else_=0,
                ),
                atualizado_em=func.now(),
            )
            .returning(Item)
        )
        return await self._session.scalar(stmt)

    async def devolver_cota_para_disponivel(
        self, item_id: uuid.UUID, quantidade: int, barraca_id: uuid.UUID
    ) -> Item | None:
        """Devolve cota não vendida ao `quantidade_disponivel` da barraca."""
        stmt = (
            update(Item)
            .where(Item.id == item_id, Item.barraca_id == barraca_id)
            .values(
                quantidade_disponivel=Item.quantidade_disponivel + quantidade,
                quantidade_reservada=case(
                    (Item.quantidade_reservada >= quantidade, Item.quantidade_reservada - quantidade),
                    else_=0,
                ),
                atualizado_em=func.now(),
            )
            .returning(Item)
        )
        return await self._session.scalar(stmt)
