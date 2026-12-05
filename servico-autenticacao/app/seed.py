"""Seed inicial idempotente: login mestre + duas barracas de demonstração.

Uso:
    python -m app.seed

As senhas vêm de `SEED_ADMIN_SENHA` / `SEED_BARRACA_SENHA` (ver `.env.example`).
Rodar de novo não altera senhas existentes: cria o que falta (chaveado pelo
`login` único) e realinha de forma idempotente o UUID das barracas de demo
(`barraca01` / `barraca02`) em bancos semeados antes da adoção dos UUIDs
canônicos compartilhados com `estoque_db`.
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
# `frontend-pwa/js/mock_backend.js` para que o `barraca_id` emitido no JWT
# coincida com o estoque inicial de cada barraca.
BARRACA_IDS_SEED: dict[str, uuid.UUID] = {
    "barraca01": uuid.UUID("aaaaaaaa-1111-1111-1111-111111111111"),
    "barraca02": uuid.UUID("bbbbbbbb-2222-2222-2222-222222222222"),
}


async def _por_login(sessao: AsyncSession, login: str) -> Usuario | None:
    return (
        await sessao.execute(select(Usuario).where(Usuario.login == login))
    ).scalar_one_or_none()


async def _realinhar_barraca_canonica(
    sessao: AsyncSession,
    usuario: Usuario,
    nome_padrao: str,
    barraca_id_canonico: uuid.UUID,
) -> bool:
    """Realinha `barracas.id` e `usuarios.barraca_id` para o UUID canônico.

    Mantém `usuario.id`, `usuario.senha_hash`, `usuario.ativo`, `barraca.ativa`
    e eventuais `refresh_tokens` (FK em `usuarios.id`), sem exigir `ON UPDATE
    CASCADE` na FK `usuarios.barraca_id -> barracas.id`.
    """
    antiga_id = usuario.barraca_id
    if antiga_id == barraca_id_canonico:
        return False

    antiga_barraca = await sessao.get(Barraca, antiga_id) if antiga_id is not None else None
    barraca_canonica = await sessao.get(Barraca, barraca_id_canonico)
    if barraca_canonica is None:
        barraca_canonica = Barraca(
            id=barraca_id_canonico,
            nome=antiga_barraca.nome if antiga_barraca is not None else nome_padrao,
            ativa=antiga_barraca.ativa if antiga_barraca is not None else True,
        )
        sessao.add(barraca_canonica)
        await sessao.flush()

    if antiga_id is not None:
        await sessao.execute(
            update(Usuario)
            .where(Usuario.barraca_id == antiga_id)
            .values(barraca_id=barraca_id_canonico)
        )
    usuario.barraca_id = barraca_id_canonico
    await sessao.flush()

    if antiga_barraca is not None:
        await sessao.delete(antiga_barraca)
        await sessao.flush()

    logger.info(
        "Barraca '%s' realinhada para UUID canônico %s (anterior: %s)",
        usuario.login,
        barraca_id_canonico,
        antiga_id,
    )
    return True


async def executar_seed(sessao: AsyncSession) -> list[str]:
    """Cria o que falta, realinha barracas legadas e devolve os logins criados."""
    criados: list[str] = []

    if await _por_login(sessao, settings.seed_admin_login) is None:
        sessao.add(
            Usuario(
                nome="Login Mestre",
                login=settings.seed_admin_login,
                senha_hash=hash_senha(settings.seed_admin_senha),
                role="ADMIN",
                barraca_id=None,
                ativo=True,
            )
        )
        criados.append(settings.seed_admin_login)

    for nome, login in BARRACAS_SEED:
        barraca_id_canonico = BARRACA_IDS_SEED.get(login)
        usuario_existente = await _por_login(sessao, login)
        if usuario_existente is not None:
            if barraca_id_canonico is not None:
                await _realinhar_barraca_canonica(
                    sessao,
                    usuario=usuario_existente,
                    nome_padrao=nome,
                    barraca_id_canonico=barraca_id_canonico,
                )
            continue

        barraca = (
            await sessao.get(Barraca, barraca_id_canonico)
            if barraca_id_canonico is not None
            else None
        )
        if barraca is None:
            barraca = (
                Barraca(id=barraca_id_canonico, nome=nome, ativa=True)
                if barraca_id_canonico is not None
                else Barraca(nome=nome, ativa=True)
            )
            sessao.add(barraca)
            await sessao.flush()

        sessao.add(
            Usuario(
                nome=nome,
                login=login,
                senha_hash=hash_senha(settings.seed_barraca_senha),
                role="BARRACA",
                barraca_id=barraca.id,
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
