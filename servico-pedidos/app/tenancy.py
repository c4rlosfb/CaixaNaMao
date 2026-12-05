"""Constantes de multi-tenancy (barracas) compartilhadas no servico-pedidos.

Alinhadas com `servico-estoque/app/tenancy.py`, `scripts/seed_dev.sql` e
`frontend-pwa/js/mock_backend.js` para garantir que tokens JWT emitidos pelo
`servico-autenticacao` apontem para os mesmos tenants do banco de estoque.
"""

from __future__ import annotations

import uuid

BARRACA_01_ID = uuid.UUID("aaaaaaaa-1111-1111-1111-111111111111")
BARRACA_02_ID = uuid.UUID("bbbbbbbb-2222-2222-2222-222222222222")

# Tenant padrão usado quando um token legado/demo não informa `barraca_id`.
BARRACA_PADRAO_ID = BARRACA_01_ID
