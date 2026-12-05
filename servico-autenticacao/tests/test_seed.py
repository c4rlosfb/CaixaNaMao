"""Testes do seed inicial idempotente."""

from __future__ import annotations

import uuid

from sqlalchemy import func, select

from app.config import settings
from app.models.entities import Barraca, Usuario
from app.security import hash_senha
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


async def test_seed_realinha_uuids_em_banco_previamente_semeado(session_factory) -> None:
    """Regressão do review do PR #70: bancos antigos com UUIDs aleatórios são realinhados."""
    ids_antigos: dict[str, uuid.UUID] = {}
    hashes_antigos: dict[str, str] = {}

    async with session_factory() as sessao:
        for nome, login in BARRACAS_SEED:
            antigo_id = uuid.uuid4()
            ids_antigos[login] = antigo_id
            barraca_antiga = Barraca(id=antigo_id, nome=nome, ativa=True)
            sessao.add(barraca_antiga)
            await sessao.flush()

            senha_custom = hash_senha(f"senha-custom-{login}")
            hashes_antigos[login] = senha_custom
            sessao.add(
                Usuario(
                    nome=nome,
                    login=login,
                    senha_hash=senha_custom,
                    role="BARRACA",
                    barraca_id=antigo_id,
                    ativo=True,
                )
            )
        await sessao.commit()

    # Executa seed sobre o banco legado (admin criado; barracas existentes realinhadas)
    async with session_factory() as sessao:
        criados = await executar_seed(sessao)
    assert criados == [settings.seed_admin_login]

    async with session_factory() as sessao:
        total_barracas = await sessao.scalar(select(func.count()).select_from(Barraca))
        assert total_barracas == len(BARRACAS_SEED)

        for _, login in BARRACAS_SEED:
            usuario = (
                await sessao.execute(select(Usuario).where(Usuario.login == login))
            ).scalar_one()
            assert usuario.barraca_id == BARRACA_IDS_SEED[login]
            assert usuario.senha_hash == hashes_antigos[login]
            assert await sessao.get(Barraca, ids_antigos[login]) is None
            assert await sessao.get(Barraca, BARRACA_IDS_SEED[login]) is not None

    # Segunda execução continua 100% idempotente
    async with session_factory() as sessao:
        assert await executar_seed(sessao) == []
