"""Multi-tenancy e escrow por terminal no `estoque_db` (issue #50).

Os testes rodam em SQLite (mesmos modelos que o PostgreSQL usa), cobrindo os
critérios de aceite da issue:

* isolamento por `barraca_id` (um item de outra barraca não é visível nem
  reservável, mesmo conhecendo o UUID);
* `CHECK` de saldo não negativo em `itens` e `cotas_terminais`;
* `UNIQUE (pedido_id, item_id, tipo)` do ledger (idempotência);
* `UNIQUE (barraca_id, item_id, terminal_id)` de `cotas_terminais` habilitando
  UPSERT atômico de cota por terminal;
* índices compostos criados pelos modelos (`idx_itens_barraca_id`,
  `ix_cotas_terminais_barraca_terminal`, `ix_cotas_terminais_expira_em`).
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import inspect, select, update
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.cota_terminal import CotaTerminal
from app.models.enums import TipoMovimentacao
from app.models.item import Item
from app.models.movimentacao import Movimentacao
from app.services.estoque_service import EstoqueService, StatusReserva
from app.tenancy import BARRACA_01_ID, BARRACA_02_ID

pytestmark = pytest.mark.asyncio


async def _criar_item(
    session_factory: async_sessionmaker[AsyncSession],
    *,
    barraca_id: uuid.UUID,
    quantidade: int = 10,
    nome: str = "Coxinha",
) -> uuid.UUID:
    async with session_factory() as session:
        item = Item(
            barraca_id=barraca_id,
            nome=nome,
            quantidade_disponivel=quantidade,
            quantidade_reservada=0,
        )
        session.add(item)
        await session.commit()
        return item.id


async def _reservar(session_factory, lock_manager, item_id, barraca_id, quantidade=1):
    async with session_factory() as session:
        servico = EstoqueService(session, lock_manager)
        return await servico.reservar(
            item_id=item_id,
            quantidade=quantidade,
            pedido_id=uuid.uuid4(),
            request_uuid=uuid.uuid4(),
            barraca_id=barraca_id,
        )


async def _saldos(session_factory, item_id) -> tuple[int, int]:
    async with session_factory() as session:
        item = await session.get(Item, item_id)
        return item.quantidade_disponivel, item.quantidade_reservada


# ---------------------------------------------------------------------------
# Isolamento por barraca
# ---------------------------------------------------------------------------
async def test_item_de_outra_barraca_nao_e_visivel(
    session_factory, lock_manager
) -> None:
    item_b1 = await _criar_item(session_factory, barraca_id=BARRACA_01_ID)

    async with session_factory() as session:
        servico = EstoqueService(session, lock_manager)
        assert await servico.consultar(item_b1, BARRACA_01_ID) is not None
        assert await servico.consultar(item_b1, BARRACA_02_ID) is None


async def test_reserva_com_barraca_errada_nao_altera_o_item(
    session_factory, lock_manager
) -> None:
    item_b1 = await _criar_item(session_factory, barraca_id=BARRACA_01_ID, quantidade=5)

    resultado = await _reservar(
        session_factory, lock_manager, item_b1, BARRACA_02_ID, quantidade=2
    )

    assert resultado.status is StatusReserva.ITEM_NAO_ENCONTRADO
    assert await _saldos(session_factory, item_b1) == (5, 0)

    async with session_factory() as session:
        total = await session.scalar(select(Movimentacao).where(Movimentacao.item_id == item_b1))
        assert total is None, "nenhum lançamento pode ser criado para outro tenant"


async def test_reserva_na_barraca_01_nao_afeta_a_barraca_02(
    session_factory, lock_manager
) -> None:
    item_b1 = await _criar_item(session_factory, barraca_id=BARRACA_01_ID, quantidade=10)
    item_b2 = await _criar_item(session_factory, barraca_id=BARRACA_02_ID, quantidade=10)

    resultado = await _reservar(session_factory, lock_manager, item_b1, BARRACA_01_ID, 3)

    assert resultado.status is StatusReserva.CONFIRMADO
    assert await _saldos(session_factory, item_b1) == (7, 3)
    assert await _saldos(session_factory, item_b2) == (10, 0)

    async with session_factory() as session:
        movimentacao = await session.scalar(
            select(Movimentacao).where(Movimentacao.item_id == item_b1)
        )
        assert movimentacao is not None
        assert movimentacao.barraca_id == BARRACA_01_ID


# ---------------------------------------------------------------------------
# Constraints de integridade
# ---------------------------------------------------------------------------
async def test_check_impede_saldo_disponivel_negativo(session_factory) -> None:
    item_id = await _criar_item(session_factory, barraca_id=BARRACA_01_ID, quantidade=0)

    async with session_factory() as session:
        with pytest.raises(IntegrityError):
            await session.execute(
                update(Item).where(Item.id == item_id).values(quantidade_disponivel=-1)
            )
            await session.commit()
        await session.rollback()


async def test_ledger_unique_por_pedido_item_tipo(session_factory) -> None:
    item_id = await _criar_item(session_factory, barraca_id=BARRACA_01_ID)
    pedido_id = uuid.uuid4()

    async with session_factory() as session:
        session.add(
            Movimentacao(
                barraca_id=BARRACA_01_ID,
                item_id=item_id,
                tipo=TipoMovimentacao.RESERVA.value,
                quantidade=1,
                pedido_id=pedido_id,
            )
        )
        await session.commit()

    async with session_factory() as session:
        session.add(
            Movimentacao(
                barraca_id=BARRACA_01_ID,
                item_id=item_id,
                tipo=TipoMovimentacao.RESERVA.value,
                quantidade=1,
                pedido_id=pedido_id,
            )
        )
        with pytest.raises(IntegrityError):
            await session.commit()
        await session.rollback()


async def test_cota_terminal_upsert_atomico_e_check(session_factory) -> None:
    item_id = await _criar_item(session_factory, barraca_id=BARRACA_02_ID, quantidade=20)
    terminal_id = uuid.uuid4()
    expira_em = datetime.now(timezone.utc) + timedelta(hours=2)

    async def _upsert(quantidade: int) -> None:
        async with session_factory() as session:
            stmt = sqlite_insert(CotaTerminal).values(
                id=uuid.uuid4(),
                barraca_id=BARRACA_02_ID,
                item_id=item_id,
                terminal_id=terminal_id,
                quantidade_alocada=quantidade,
                expira_em=expira_em,
            )
            stmt = stmt.on_conflict_do_update(
                index_elements=["barraca_id", "item_id", "terminal_id"],
                set_={"quantidade_alocada": CotaTerminal.quantidade_alocada + quantidade},
            )
            await session.execute(stmt)
            await session.commit()

    await _upsert(5)
    await _upsert(7)

    async with session_factory() as session:
        cota = await session.scalar(
            select(CotaTerminal).where(CotaTerminal.terminal_id == terminal_id)
        )
        assert cota is not None
        assert cota.quantidade_alocada == 12

        with pytest.raises(IntegrityError):
            await session.execute(
                update(CotaTerminal)
                .where(CotaTerminal.terminal_id == terminal_id)
                .values(quantidade_alocada=-1)
            )
            await session.commit()
        await session.rollback()


async def test_indices_multitenant_existem(engine) -> None:
    async with engine.connect() as conn:
        indices_itens = await conn.run_sync(
            lambda sync_conn: [i["name"] for i in inspect(sync_conn).get_indexes("itens")]
        )
        indices_cotas = await conn.run_sync(
            lambda sync_conn: [
                i["name"] for i in inspect(sync_conn).get_indexes("cotas_terminais")
            ]
        )

    assert "idx_itens_barraca_id" in indices_itens
    assert "ix_cotas_terminais_barraca_terminal" in indices_cotas
    assert "ix_cotas_terminais_expira_em" in indices_cotas
