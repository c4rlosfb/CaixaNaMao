"""Testes do seed inicial idempotente."""

from __future__ import annotations

from sqlalchemy import func, select

from app.config import settings
from app.models.entities import Barraca, Loja, Usuario
from app.seed import BARRACA_IDS_SEED, BARRACAS_SEED, executar_seed
from app.tenancy import LOJA_PADRAO_ID, LOJA_PADRAO_SLUG


async def test_seed_cria_admin_loja_e_duas_barracas(session_factory, monkeypatch) -> None:
    async with session_factory() as sessao:
        criados = await executar_seed(sessao)

    assert set(criados) == {
        settings.seed_admin_login,
        settings.seed_loja_login,
        *(login for _, login in BARRACAS_SEED),
    }

    async with session_factory() as sessao:
        admin = (
            await sessao.execute(
                select(Usuario).where(Usuario.login == settings.seed_admin_login)
            )
        ).scalar_one()
        assert admin.role == "ADMIN"
        assert admin.barraca_id is None
        assert admin.loja_id is None

        loja = await sessao.get(Loja, LOJA_PADRAO_ID)
        assert loja is not None
        assert loja.slug == LOJA_PADRAO_SLUG
        assert loja.ativa is True

        operador = (
            await sessao.execute(
                select(Usuario).where(Usuario.login == settings.seed_loja_login)
            )
        ).scalar_one()
        assert operador.role == "LOJA"
        assert operador.barraca_id is None
        assert operador.loja_id == LOJA_PADRAO_ID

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
            assert barraca.loja_id == LOJA_PADRAO_ID


async def test_seed_realinha_barraca_antiga_para_uuid_canonico(session_factory) -> None:
    """Bancos criados antes da Sprint 5 têm UUID aleatório; o seed reconcilia."""
    import uuid

    from app.security import hash_senha

    antigo_id = uuid.uuid4()
    senha_hash_antigo = hash_senha("senha-legada")
    async with session_factory() as sessao:
        sessao.add(
            Loja(
                id=LOJA_PADRAO_ID,
                nome="CaixaNaMão Demo",
                slug=LOJA_PADRAO_SLUG,
                ativa=True,
            )
        )
        barraca = Barraca(
            id=antigo_id,
            nome="Barraca 01 - Carlos & Edu",
            ativa=True,
            loja_id=LOJA_PADRAO_ID,
        )
        sessao.add(barraca)
        await sessao.flush()
        sessao.add(
            Usuario(
                nome="Barraca 01 - Carlos & Edu",
                login="barraca01",
                senha_hash=senha_hash_antigo,
                role="BARRACA",
                barraca_id=antigo_id,
                oauth_provider="local",
                ativo=True,
            )
        )
        await sessao.commit()

    async with session_factory() as sessao:
        await executar_seed(sessao)

    async with session_factory() as sessao:
        usuario = (
            await sessao.execute(select(Usuario).where(Usuario.login == "barraca01"))
        ).scalar_one()
        assert usuario.barraca_id == BARRACA_IDS_SEED["barraca01"]
        assert usuario.senha_hash == senha_hash_antigo
        assert await sessao.get(Barraca, antigo_id) is None
        total = await sessao.scalar(select(func.count()).select_from(Barraca))
        assert total == 2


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
        # admin + duas credenciais BARRACA + operador LOJA
        assert total_usuarios == 1 + len(BARRACAS_SEED) + 1
