"""Constantes de tenancy do `estoque_db` (ADR-008 — issue #50).

As duas barracas de demonstração usam UUIDs fixos para que o seed do
`estoque_db` (`scripts/seed_dev.sql` / `app/demo_seed.py`) e o mock do PWA
(`frontend-pwa/js/mock_backend.js`) falem exatamente dos mesmos tenants.

`BARRACA_PADRAO_ID` é o tenant legado: o contrato gRPC define `barraca_id`
opcional ("vazio = barraca default legada") para que clientes da Sprint 3
continuem funcionando enquanto o `servico-pedidos` não propaga o tenant do
JWT (issue #52).
"""

from __future__ import annotations

import uuid

# Barraca 01 - Carlos & Edu (tenant legado / default do contrato)
BARRACA_01_ID = uuid.UUID("aaaaaaaa-1111-1111-1111-111111111111")

# Barraca 02 - Luan
BARRACA_02_ID = uuid.UUID("bbbbbbbb-2222-2222-2222-222222222222")

BARRACA_PADRAO_ID = BARRACA_01_ID

#: Barracas criadas pelo seed de demonstração (ordem usada nos seeds).
BARRACAS_SEED = (BARRACA_01_ID, BARRACA_02_ID)
