"""Testes do endpoint de reestoque de demonstração e sincronia do seed."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select

from app.config import settings
from app.demo_seed import ITENS_SEED_DEMO
from app.health import criar_app_health
from app.models.cota_terminal import CotaTerminal
from app.models.item import Item


async def _cliente(app) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")


async def test_reestocar_desabilitado_por_padrao(
    session_factory,
    redis_fake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sem a flag PERMITIR_REESTOQUE_DEMO, POST /reestocar deve responder 404."""
    monkeypatch.setattr(settings, "permitir_reestoque_demo", False)
    app = criar_app_health(session_factory=session_factory, redis_client=redis_fake)

    async with await _cliente(app) as cliente:
        resposta = await cliente.post("/reestocar")

    assert resposta.status_code == 404
    rotas_http = {r.path for r in app.routes if hasattr(r, "methods")}
    assert rotas_http == {"/health", "/health/ready"}


async def test_reestocar_habilitado_restaura_saldos_e_preserva_lock_ativo(
    session_factory,
    redis_fake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Restaura os 6 itens (2 barracas) sem apagar chaves de lock do Redis (ADR-004)."""
    monkeypatch.setattr(settings, "permitir_reestoque_demo", True)
    chave_lock = "lock:estoque:44444444-4444-4444-4444-444444444444"
    await redis_fake.set(chave_lock, "dono-em-voo", nx=True, ex=30)

    # Simula item já esgotado antes do reset
    agua = ITENS_SEED_DEMO[3]
    async with session_factory() as session:
        session.add(
            Item(
                id=agua["id"],
                barraca_id=agua["barraca_id"],
                nome=agua["nome"],
                descricao=agua["descricao"],
                preco=agua["preco"],
                quantidade_disponivel=0,
                quantidade_reservada=1,
            )
        )
        await session.commit()

    app = criar_app_health(session_factory=session_factory, redis_client=redis_fake)
    async with await _cliente(app) as cliente:
        resposta = await cliente.post("/reestocar")

    assert resposta.status_code == 200
    assert resposta.json()["status"] == "ok"
    assert resposta.headers.get("deprecation") == "true"

    # Confirma restauração no banco
    async with session_factory() as session:
        for esperado in ITENS_SEED_DEMO:
            item_db = await session.get(Item, esperado["id"])
            assert item_db is not None
            assert item_db.nome == esperado["nome"]
            assert item_db.preco == esperado["preco"]
            assert item_db.quantidade_disponivel == esperado["quantidade_disponivel"]
            assert item_db.quantidade_reservada == esperado["quantidade_reservada"]

    # Lock ativo no Redis não pode ser deletado sem verificação de posse
    assert await redis_fake.get(chave_lock) == "dono-em-voo"


async def test_reestocar_limpa_cotas_terminais_ativas(
    session_factory,
    redis_fake,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST /reestocar limpa cotas_terminais dos itens de demo para preservar invariante Escrow."""
    monkeypatch.setattr(settings, "permitir_reestoque_demo", True)
    coxinha = ITENS_SEED_DEMO[0]

    async with session_factory() as session:
        session.add(
            Item(
                id=coxinha["id"],
                barraca_id=coxinha["barraca_id"],
                nome=coxinha["nome"],
                descricao=coxinha["descricao"],
                preco=coxinha["preco"],
                quantidade_disponivel=5,
                quantidade_reservada=5,
            )
        )
        session.add(
            CotaTerminal(
                barraca_id=coxinha["barraca_id"],
                item_id=coxinha["id"],
                terminal_id=uuid.uuid4(),
                quantidade_alocada=5,
                expira_em=datetime.now(timezone.utc) + timedelta(hours=2),
            )
        )
        await session.commit()

    app = criar_app_health(session_factory=session_factory, redis_client=redis_fake)
    async with await _cliente(app) as cliente:
        resposta = await cliente.post("/reestocar")

    assert resposta.status_code == 200
    async with session_factory() as session:
        item_db = await session.get(Item, coxinha["id"])
        assert item_db is not None
        assert item_db.quantidade_disponivel == coxinha["quantidade_disponivel"]
        assert item_db.quantidade_reservada == 0
        total_cotas = await session.scalar(select(func.count()).select_from(CotaTerminal))
        assert total_cotas == 0


def test_demo_seed_sincronizado_com_seed_dev_sql() -> None:
    """Garante que ITENS_SEED_DEMO permanece alinhado com scripts/seed_dev.sql."""
    seed_path = Path(__file__).resolve().parents[2] / "scripts" / "seed_dev.sql"
    if not seed_path.exists():
        pytest.skip("scripts/seed_dev.sql não disponível dentro da imagem de build isolada")

    conteudo_seed = seed_path.read_text(encoding="utf-8")
    for item in ITENS_SEED_DEMO:
        assert str(item["id"]) in conteudo_seed
        assert item["nome"] in conteudo_seed
        assert f"{item['preco']:.2f}" in conteudo_seed
        assert f"{item['preco']:.2f}, {item['quantidade_disponivel']}, 0" in conteudo_seed
