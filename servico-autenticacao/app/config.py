"""Configuração do servico-autenticacao (12-factor: tudo por variável de ambiente).

Os defaults existem para que a suíte de testes e o serviço subam em desenvolvimento
**sem** nenhum `.env` (o `.env.example` documenta todas as variáveis). Em produção,
nada de sensível fica no default.
"""

from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Variáveis de ambiente do serviço."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Banco de dados: autenticacao_db (ADR-003) ---
    database_url: str = (
        "postgresql+asyncpg://auth_user:auth_pass@localhost:5432/autenticacao_db"
    )
    db_pool_size: int = 5
    db_max_overflow: int = 10

    # --- JWT: emissão e validação local HS256 (ADR-001/ADR-008) ---
    jwt_secret: str = "dev-secret-troque-em-producao"
    jwt_algorithm: str = "HS256"
    access_token_expire_minutes: int = 15
    refresh_token_expire_days: int = 7

    # --- Hash de senha (bcrypt) ---
    # Custo default do bcrypt; os testes baixam via monkeypatch para não pesar.
    senha_bcrypt_rounds: int = 12

    # --- CORS (PWA em HTTPS + localhost) ---
    # Lista separada por vírgula; o default cobre o desenvolvimento local.
    cors_allowed_origins: str = (
        "http://localhost:3000,http://localhost:8000,http://127.0.0.1:3000"
    )

    # --- Seed inicial idempotente (demo em aula) ---
    seed_admin_login: str = "admin"
    seed_admin_senha: str = "admin-demo-123"
    seed_barraca_senha: str = "barraca-demo-123"

    # --- Observabilidade ---
    log_level: str = "INFO"

    @property
    def cors_origins_list(self) -> list[str]:
        """Origens permitidas como lista, ignorando entradas vazias."""
        return [origem.strip() for origem in self.cors_allowed_origins.split(",") if origem.strip()]


settings = Settings()
