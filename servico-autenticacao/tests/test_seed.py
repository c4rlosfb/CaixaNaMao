"""Testes do seed inicial idempotente."""

from __future__ import annotations

from sqlalchemy import func, select

from app.config import settings
from app.models.entities import Barraca, Usuario
from app.seed import BARRACA_IDS_SEED, BARRACAS_SEED, executar_seed


async def test_seed_cria_admin_e_duas_barracas(session_factory, monkeypatch) -> None:
    async with session_factory() as sessao:
        criados = await executar_seed(sessao)

    assert set(criados) == {settings.seed_admin_login, *(login for _, login in BARRACAS_SEED)}

    async with session_factory() as sessao:
        admin = (
            await sessao.execute(
                select(Usuario).where(Usuario.login == settings.seed_admin_login)
            )
        ).scalar_one()
        assert admin.role == "ADMIN"
        assert admin.barraca_id is None

        total_barracas = await sessao.scalar(select(func.count()).select_from(Barraca))
        assert total_barracas == 2

        for nome, login in BARRACAS_SEED:
            usuario = (
                await sessao.execute(select(Usuario).where(Usuario.login == login))
            ).scalar_one()
            assert usuario.role == "BARRACA"
            barraca = await sessao.get(Barraca, usuario.barraca_id)
            assert barraca.nome == nome
            assert barraca.ativa is True
            assert barraca.id == BARRACA_IDS_SEED[login]


async def test_seed_e_idempotente_e_nao_troca_senha_existente(session_factory) -> None:
    async with session_factory() as sessao:
        await executar_seed(sessao)

    async with session_factory() as sessao:
        admin_antes = (
            await sessao.execute(
                select(Usuario).where(Usuario.login == settings.seed_admin_login)
            )
        ).scalar_one()
        hash_antes = admin_antes.senha_hash

    async with session_factory() as sessao:
        criados = await executar_seed(sessao)
    assert criados == []

    async with session_factory() as sessao:
        admin_depois = (
            await sessao.execute(
                select(Usuario).where(Usuario.login == settings.seed_admin_login)
            )
        ).scalar_one()
        assert admin_depois.senha_hash == hash_antes
        total_usuarios = await sessao.scalar(select(func.count()).select_from(Usuario))
        assert total_usuarios == 1 + len(BARRACAS_SEED)
