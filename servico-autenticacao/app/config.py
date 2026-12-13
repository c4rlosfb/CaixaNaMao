"""Configuração do servico-autenticacao (12-factor: tudo por variável de ambiente).

Os defaults existem para que a suíte de testes e o serviço subam em desenvolvimento
**sem** nenhum `.env` (o `.env.example` documenta todas as variáveis). Em produção,
nada de sensível fica no default.
"""

from __future__ import annotations

from pydantic import AliasChoices, Field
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
    # Réplica de leitura opcional (issue #96). Vazio = usa o primário, que é o
    # comportamento dos testes SQLite e do desenvolvimento sem réplica.
    db_read_url: str = Field(
        default="",
        validation_alias=AliasChoices("DATABASE_READ_URL", "DB_READ_URL"),
    )
    db_read_pool_size: int = 1
    db_read_max_overflow: int = 1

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
    seed_loja_login: str = "loja01"
    seed_loja_senha: str = "loja-demo-123"

    # --- OAuth 2.0 / PKCE (Sprint 5 — issue #62) ---
    # `oauth_provider` é o provedor usado quando só as variáveis genéricas
    # OAUTH_CLIENT_ID/SECRET forem definidas (compatibilidade com o contrato
    # original da issue). Para os dois botões do PWA, configure os pares
    # OAUTH_GOOGLE_* e OAUTH_GITHUB_*.
    oauth_provider: str = "google"
    oauth_client_id: str = ""
    oauth_client_secret: str = ""
    oauth_redirect_uri: str = "http://localhost:3000/"
    oauth_allowed_redirect_uris: str = ""
    oauth_admin_emails: str = ""
    oauth_default_barraca_id: str = "aaaaaaaa-1111-1111-1111-111111111111"
    oauth_state_ttl_segundos: int = 600
    oauth_http_timeout_segundos: float = 10.0

    oauth_google_client_id: str = ""
    oauth_google_client_secret: str = ""
    oauth_google_authorize_url: str = "https://accounts.google.com/o/oauth2/v2/auth"
    oauth_google_token_url: str = "https://oauth2.googleapis.com/token"
    oauth_google_userinfo_url: str = "https://openidconnect.googleapis.com/v1/userinfo"
    oauth_google_scope: str = "openid email profile"

    oauth_github_client_id: str = ""
    oauth_github_client_secret: str = ""
    oauth_github_authorize_url: str = "https://github.com/login/oauth/authorize"
    oauth_github_token_url: str = "https://github.com/login/oauth/access_token"
    oauth_github_userinfo_url: str = "https://api.github.com/user"
    oauth_github_emails_url: str = "https://api.github.com/user/emails"
    oauth_github_scope: str = "read:user user:email"

    # Token compartilhado entre os microsserviços e o endpoint interno
    # POST /audit/events. Vazio = endpoint recusa toda chamada (fail closed).
    internal_audit_token: str = ""

    # --- Consumidor SQS de auditoria (issue #96) ---
    # A fila é provisionada por infra/localstack/init-sqs.sh e
    # scripts/configurar_sqs.sh; o worker só inicia quando há SQS configurado.
    aws_endpoint_url: str | None = None
    aws_default_region: str = "us-east-1"
    aws_access_key_id: str | None = None
    aws_secret_access_key: str | None = None
    aws_session_token: str | None = None
    sqs_queue_auditoria: str = "caixanamao-auditoria-eventos"
    sqs_auditoria_worker_habilitado: bool = True
    sqs_auditoria_wait_time_seconds: int = 10
    sqs_auditoria_max_messages: int = 10
    # 120s evita reentrega enquanto a sessão grava no banco sob carga.
    sqs_auditoria_visibility_timeout: int = 120
    sqs_auto_create_queues: bool = True

    # --- Observabilidade ---
    log_level: str = "INFO"

    @property
    def cors_origins_list(self) -> list[str]:
        """Origens permitidas como lista, ignorando entradas vazias."""
        return [origem.strip() for origem in self.cors_allowed_origins.split(",") if origem.strip()]

    @property
    def oauth_admin_emails_list(self) -> list[str]:
        """E-mails com privilégio ADMIN no fluxo OAuth (case-insensitive)."""
        return [
            email.strip().lower()
            for email in self.oauth_admin_emails.split(",")
            if email.strip()
        ]

    @property
    def oauth_allowed_redirect_uris_list(self) -> list[str]:
        """Allowlist exata de redirect URIs; vazia = fail-closed (só OAUTH_REDIRECT_URI)."""
        return [
            uri.strip()
            for uri in self.oauth_allowed_redirect_uris.split(",")
            if uri.strip()
        ]


settings = Settings()
