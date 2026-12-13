"""Sessão de leitura da réplica (issue #96)."""

from __future__ import annotations

import pytest

from app import db as db_module

pytestmark = pytest.mark.asyncio


async def test_sem_database_read_url_a_engine_de_leitura_e_a_primaria() -> None:
    """O default vazio (tests/dev) não cria uma segunda engine."""
    assert db_module.read_engine is db_module.engine
