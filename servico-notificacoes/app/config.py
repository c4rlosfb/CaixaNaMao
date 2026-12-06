"""Configuração do servico-notificacoes (12-factor: tudo por variável de ambiente).

Os defaults permitem subir o serviço em desenvolvimento e executar a suíte de
testes sem exigir um `.env` manual. Em produção (AWS real), deixe
`AWS_ENDPOINT_URL` vazio para usar o endpoint oficial da AWS SQS e a IAM Role
da instância EC2 (ou preencha `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` e
`AWS_SESSION_TOKEN` no AWS Academy Sandbox).
"""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Variáveis de ambiente do serviço de notificações."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Mensageria AWS SQS / LocalStack (ADR-005) ---
    aws_endpoint_url: str | None = None  # None/vazio em AWS real; http://localstack:4566 em dev
    aws_default_region: str = "us-east-1"
    aws_access_key_id: str | None = None
    aws_secret_access_key: str | None = None
    aws_session_token: str | None = None
    sqs_queue_pedidos: str = "caixanamao-pedidos-criados"
    sqs_queue_estoque: str = "caixanamao-estoque-atualizado"
    sqs_wait_time_seconds: int = Field(default=10, ge=0, le=20)
    sqs_max_messages: int = Field(default=10, ge=1, le=10)
    sqs_visibility_timeout: int = Field(default=30, ge=5, le=43200)
    sqs_backoff_inicial_segundos: float = Field(default=1.0, gt=0)
    sqs_backoff_max_segundos: float = Field(default=30.0, gt=0)
    sqs_auto_create_queues: bool = True

    # --- Idempotência distribuída (Redis — TTL alinhado à retenção de 4 dias do SQS) ---
    redis_url: str = "redis://localhost:6379/0"
    idempotency_processing_ttl_segundos: int = Field(default=30, ge=5)
    idempotency_ttl_segundos: int = Field(default=345600, ge=60)
    idempotency_memory_max_items: int = Field(default=10000, ge=100)

    # --- Regras de domínio & canais ---
    limiar_estoque_baixo: int = Field(default=3, ge=0)
    historico_max_itens: int = Field(default=200, ge=10)
    webhook_notificacoes_url: str | None = None
    webhook_timeout_segundos: float = Field(default=3.0, gt=0)

    # --- Controle operacional e observabilidade ---
    worker_habilitado: bool = True
    log_level: str = "INFO"


settings = Settings()
