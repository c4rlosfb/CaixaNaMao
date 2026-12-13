"""Constantes de hierarquia (lojas) compartilhadas no servico-autenticacao.

A loja padrão é o tenant criado pela migration `0003_hierarquia_lojas.py` para
receber todas as barracas da v1 (issue #90). O UUID é fixo para que seed,
migration e testes apontem para a mesma loja, do mesmo jeito que os UUIDs
canônicos das barracas em `app/seed.py`.
"""

from __future__ import annotations

import uuid

LOJA_PADRAO_ID = uuid.UUID("cccccccc-3333-3333-3333-333333333333")
LOJA_PADRAO_NOME = "CaixaNaMão Demo"
LOJA_PADRAO_SLUG = "caixanamao-demo"
