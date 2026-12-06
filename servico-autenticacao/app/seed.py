"""Seed inicial idempotente: login mestre + duas barracas de demonstração.

Uso:
    python -m app.seed

As senhas vêm de `SEED_ADMIN_SENHA` / `SEED_BARRACA_SENHA` (ver `.env.example`).
Rodar de novo não altera senhas existentes: apenas cria o que falta, chaveado
pelo `login` único.
"""

from __future__ import annotations

import asyncio
import logging
import uuid

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.db import AsyncSessionFactory, dispose_engine
from app.models.entities import Barraca, Usuario
from app.security import hash_senha

logger = logging.getLogger(__name__)

BARRACAS_SEED: tuple[tuple[str, str], ...] = (
    ("Barraca 01 - Carlos & Edu", "barraca01"),
    ("Barraca 02 - Luan", "barraca02"),
)

# UUIDs canônicos compartilhados com `scripts/seed_dev.sql`,
# `servico-estoque/app/tenancy.py`, `servico-pedidos/app/tenancy.py` e
# `frontend-pwa/js/mock_backend.js`. Sem eles, o `barraca_id` emitido no JWT
# apontaria para um tenant diferente do catálogo/estoque inicial.
BARRACA_IDS_SEED: dict[str, uuid.UUID] = {
    "barraca01": uuid.UUID("aaaaaaaa-1111-1111-1111-111111111111"),
    "barraca02": uuid.UUID("bbbbbbbb-2222-2222-2222-222222222222"),
}


async def _por_login(sessao: AsyncSession, login: str) -> Usuario | None:
    return (
        await sessao.execute(select(Usuario).where(Usuario.login == login))
    ).scalar_one_or_none()


async def _alinhar_barraca_existente(
    sessao: AsyncSession, login: str, usuario: Usuario
) -> None:
    """Move uma barraca demo antiga para o UUID canônico sem trocar a senha.

    Bancos criados antes da Sprint 5 têm UUIDs aleatórios em `barracas`; depois
    que o estoque passou a usar os UUIDs canônicos (`aaaa...`/`bbbb...`), o JWT
    apontaria para um tenant sem estoque. A reconciliação é idempotente: cria o
    tenant canônico se necessário, move todos os usuários e remove o antigo.
    """
    destino_id = BARRACA_IDS_SEED.get(login)
    if destino_id is None or usuario.barraca_id is None:
        return

    atual = await sessao.get(Barraca, usuario.barraca_id)
    if atual is None or atual.id == destino_id:
        return

    destino = await sessao.get(Barraca, destino_id)
    if destino is None:
        destino = Barraca(
            id=destino_id,
            nome=atual.nome,
            ativa=atual.ativa,
            criado_em=atual.criado_em,
        )
        sessao.add(destino)
        await sessao.flush()
    elif atual.ativa and not destino.ativa:
        destino.ativa = True

    await sessao.execute(
        update(Usuario).where(Usuario.barraca_id == atual.id).values(barraca_id=destino.id)
    )
    await sessao.flush()
    await sessao.delete(atual)
    await sessao.flush()
    logger.info("Barraca %s realinhada para o UUID canônico %s", login, destino.id)


async def executar_seed(sessao: AsyncSession) -> list[str]:
    """Cria o que falta e devolve os logins criados nesta execução."""
    criados: list[str] = []

    if await _por_login(sessao, settings.seed_admin_login) is None:
        sessao.add(
            Usuario(
                nome="Login Mestre",
                login=settings.seed_admin_login,
                senha_hash=hash_senha(settings.seed_admin_senha),
                role="ADMIN",
                barraca_id=None,
                oauth_provider="local",
                ativo=True,
            )
        )
        criados.append(settings.seed_admin_login)

    for nome, login in BARRACAS_SEED:
        existente = await _por_login(sessao, login)
        if existente is not None:
            await _alinhar_barraca_existente(sessao, login, existente)
            continue

        barraca_id = BARRACA_IDS_SEED.get(login)
        barraca = Barraca(id=barraca_id, nome=nome, ativa=True) if barraca_id else Barraca(nome=nome, ativa=True)
        sessao.add(barraca)
        await sessao.flush()

        sessao.add(
            Usuario(
                nome=nome,
                login=login,
                senha_hash=hash_senha(settings.seed_barraca_senha),
                role="BARRACA",
                barraca_id=barraca.id,
                oauth_provider="local",
                ativo=True,
            )
        )
        criados.append(login)

    await sessao.commit()
    return criados


async def main() -> None:
    """Executa o seed e imprime o resultado (idempotente)."""
    logging.basicConfig(level=logging.INFO)
    async with AsyncSessionFactory() as sessao:
        criados = await executar_seed(sessao)

    if criados:
        logger.info("Seed aplicado; credenciais criadas: %s", ", ".join(criados))
    else:
        logger.info("Seed já aplicado: nenhuma credencial nova")

    await dispose_engine()


if __name__ == "__main__":
    asyncio.run(main())
