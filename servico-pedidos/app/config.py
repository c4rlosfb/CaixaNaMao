"""Configuração do servico-pedidos (12-factor: tudo por variável de ambiente).

Os defaults abaixo existem para que a suíte de testes e o serviço subam em
desenvolvimento **sem** nenhum `.env` (o `.env.example` na raiz documenta todas
as variáveis). Em produção, nada de sensível fica no default.
"""

from __future__ import annotations

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Variáveis de ambiente do serviço."""

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Banco de dados: pedidos_db (ADR-003) ---
    database_url: str = "postgresql+asyncpg://pedidos_user:pedidos_pass@localhost:5432/pedidos_db"
    db_pool_size: int = 10
    db_max_overflow: int = 20
    # Réplica de leitura opcional (issue #96). Vazio = usa o primário.
    db_read_url: str = Field(
        default="",
        validation_alias=AliasChoices("DATABASE_READ_URL", "DB_READ_URL"),
    )
    db_read_pool_size: int = 1
    db_read_max_overflow: int = 1

    # --- JWT: validação local HS256 (ADR-001) ---
    jwt_secret: str = "dev-secret-troque-em-producao"
    jwt_algorithm: str = "HS256"

    # --- gRPC / HTTP — servico-estoque ---
    estoque_grpc_host: str = "localhost"
    estoque_grpc_port: int = 50051
    estoque_http_url: str = "http://localhost:8002"

    # --- Mensageria assíncrona (ADR-005) ---
    aws_endpoint_url: str | None = None  # None em produção real; URL do LocalStack em dev
    aws_default_region: str = "us-east-1"
    aws_access_key_id: str | None = None
    aws_secret_access_key: str | None = None
    aws_session_token: str | None = None
    sqs_queue_pedidos: str = "caixanamao-pedidos-criados"
    sqs_queue_comandos_pedidos: str = "caixanamao-comandos-pedidos"
    sqs_queue_auditoria: str = "caixanamao-auditoria-eventos"
    sqs_auditoria_habilitado: bool | None = None
    sqs_comandos_worker_habilitado: bool = True
    sqs_comandos_wait_time_seconds: int = 10
    sqs_comandos_max_messages: int = 10
    # 120s evita reentrega prematura e envio indevido à DLQ em lotes de até 10 mensagens.
    sqs_comandos_visibility_timeout: int = 120
    sqs_auto_create_queues: bool = True
    sse_timeout_segundos: float = 30.0
    sse_poll_interval_segundos: float = 0.25
    # Redis compartilhado opcional para propagar estados terminais SSE (`FALHOU`) entre réplicas.
    redis_url: str = ""
    sse_estado_ttl_segundos: int = 600

    # --- Circuit Breaker do caminho Pedidos -> Estoque (issue #16) ---
    # Depois de N falhas de transporte consecutivas o circuito abre e as chamadas
    # falham em ~0ms (503 com Retry-After) em vez de repetirem o timeout de 5s.
    circuit_breaker_falhas_limite: int = 5
    circuit_breaker_reset_segundos: float = 30.0

    # --- Auditoria OAuth serviço-a-serviço (ADR-011 / issue #63) ---
    auth_service_url: str = "http://servico-autenticacao:8001"
    internal_audit_token: str = ""
    audit_timeout_segundos: float = 2.0
    audit_max_inflight: int = 256

    # --- CORS (PWA em HTTPS + localhost) ---
    # Lista separada por vírgula; "*" mantém dev/testes abertos e em produção
    # restringe-se via CORS_ALLOWED_ORIGINS (ex.: https://caixanamao.duckdns.org).
    cors_allowed_origins: str = "*"

    # --- Observabilidade ---
    log_level: str = "INFO"

    # --- Demonstração / Desenvolvimento ---
    permitir_dev_tokens: bool = False
    permitir_reestoque_demo: bool = False
    permitir_catalogo_publico_demo: bool = False

    @property
    def cors_origins_list(self) -> list[str]:
        """Origens permitidas como lista, ignorando entradas vazias."""
        return [origem.strip() for origem in self.cors_allowed_origins.split(",") if origem.strip()]


settings = Settings()
