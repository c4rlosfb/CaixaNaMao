"""Configuração centralizada do servico-estoque (12-factor: tudo por variável de ambiente)."""

from __future__ import annotations

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Variáveis de ambiente do serviço.

    Os defaults apontam para o ambiente local do `docker-compose.yml` para que o
    serviço suba sem configuração extra em desenvolvimento; em qualquer outro
    ambiente os valores chegam por variável de ambiente (ADR-003: cada serviço
    recebe somente as credenciais do seu próprio database).
    """

    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    # --- Banco de dados: estoque_db (ADR-003) ---
    database_url: str = (
        "postgresql+asyncpg://estoque_user:estoque_pass@localhost:5432/estoque_db"
    )

    # --- Redis: distributed lock da reserva (ADR-004) ---
    redis_url: str = "redis://localhost:6379/0"
    lock_ttl_seconds: int = 5

    # --- Padrão Escrow: lease padrão das cotas por terminal (ADR-009 / issue #51) ---
    escrow_ttl_padrao_segundos: int = 28800  # 8 horas

    # --- Servidor gRPC ---
    grpc_host: str = "0.0.0.0"
    grpc_port: int = 50051
    # Backpressure real do servidor async: handlers async rodam no event loop, e
    # `maximum_concurrent_rpcs` é o limite que o grpc.aio respeita (RPCs acima do
    # limite recebem RESOURCE_EXHAUSTED). Um ThreadPoolExecutor NÃO dimensiona a
    # concorrência dos handlers async — ver app/grpc_server/server.py.
    grpc_max_concurrent_rpcs: int = 100

    # --- Health check HTTP ---
    health_host: str = "0.0.0.0"
    health_port: int = 8002

    # --- Mensageria assíncrona (ADR-005) ---
    aws_endpoint_url: str | None = None  # None = AWS real; URL do LocalStack em dev
    aws_default_region: str = "us-east-1"
    aws_access_key_id: str | None = None
    aws_secret_access_key: str | None = None
    aws_session_token: str | None = None
    sqs_queue_estoque: str = "caixanamao-estoque-atualizado"
    sqs_queue_auditoria: str = "caixanamao-auditoria-eventos"
    sqs_auditoria_habilitado: bool | None = None
    sqs_auto_create_queues: bool = True

    # --- Auditoria serviço-a-serviço (SQS primário + fallback HTTP — ADR-011 / issue #95) ---
    auth_service_url: str = "http://servico-autenticacao:8001"
    internal_audit_token: str = ""
    audit_timeout_segundos: float = 2.0
    audit_max_inflight: int = 256

    # --- Observabilidade ---
    log_level: str = "INFO"

    # --- Demonstração / Desenvolvimento ---
    permitir_reestoque_demo: bool = False


settings = Settings()


def alvo_banco_sanitizado(database_url: str) -> str:
    """Devolve `host:porta/database` da URL, sem credenciais e sem querystring.

    Usado apenas em log: a URL completa carrega a senha e pode carregar opções
    sensíveis (ex.: parâmetros de TLS), que não devem ir para o log.
    """
    sem_query = database_url.split("?", 1)[0]
    return sem_query.rsplit("@", 1)[-1]
