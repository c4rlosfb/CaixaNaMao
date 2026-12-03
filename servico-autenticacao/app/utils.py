"""Helpers de tempo: tudo em UTC, com tolerância ao `datetime` naive do SQLite.

O PostgreSQL devolve `TIMESTAMP WITH TIME ZONE` sempre com `tzinfo`; o SQLite usado
pela suíte de testes devolve naive mesmo com `DateTime(timezone=True)`. Comparar
naive com aware levanta `TypeError`, então a normalização vive aqui.
"""

from __future__ import annotations

from datetime import datetime, timezone


def utcnow() -> datetime:
    """Agora em UTC (aware)."""
    return datetime.now(timezone.utc)


def como_utc(valor: datetime) -> datetime:
    """Anexa UTC a um `datetime` naive; devolve o próprio valor quando já é aware."""
    if valor.tzinfo is None:
        return valor.replace(tzinfo=timezone.utc)
    return valor.astimezone(timezone.utc)


def expirado(quando: datetime, referencia: datetime | None = None) -> bool:
    """True quando `quando` já passou (comparação sempre aware)."""
    return como_utc(quando) <= (referencia or utcnow())
