"""Fixtures compartilhadas entre todos os testes do servico-pedidos.

Princípio: os testes usam a **API real** do serviço (`PedidoService(db, estoque,
sqs)`, sessão de banco verdadeira) e só os clientes externos (gRPC/SQS) são
substituídos. Assim o contrato testado é o que roda em produção — contratos de
mock divergentes foram um dos bloqueadores do review do PR #26.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncGenerator
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock

import jwt
import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.clients.audit_client import AuditClient, get_audit_client
from app.clients.estoque_client import (
    AlocarCotaResult,
    ConsumoCotaResult,
    CotaTerminalResult,
    DevolverCotaResult,
    EstoqueClient,
    ItemEstoqueResult,
    ListarCotasResult,
    ReestocarResult,
    ReleaseResult,
    ReservaResult,
    StatusCota,
    StatusReestoque,
    StatusReserva,
    get_estoque_client,
)
from app.clients.sqs_client import SQSClient, get_sqs_client
from app.config import settings
from app.db import get_read_db
from app.dependencies import get_db
from app.main import app
from app.models.base import Base
from app.tenancy import BARRACA_PADRAO_ID

# ---------------------------------------------------------------------------
# Banco de testes: SQLite async em arquivo (isolado por execução)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="session")
def sqlite_url(tmp_path_factory) -> str:
    caminho = tmp_path_factory.mktemp("db") / "pedidos_test.db"
    return f"sqlite+aiosqlite:///{caminho.as_posix()}"


@pytest_asyncio.fixture
async def engine(sqlite_url: str):
    eng = create_async_engine(sqlite_url, echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield eng
    await eng.dispose()


@pytest_asyncio.fixture(autouse=True)
async def setup_db(engine) -> AsyncGenerator[None, None]:
    """Recria as tabelas antes de cada teste (isolamento entre testes)."""
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
        await conn.run_sync(Base.metadata.create_all)
    yield


@pytest_asyncio.fixture
async def session_factory(engine) -> async_sessionmaker:
    return async_sessionmaker(engine, expire_on_commit=False)


@pytest_asyncio.fixture
async def db_session(session_factory) -> AsyncGenerator[AsyncSession, None]:
    async with session_factory() as session:
        yield session


# ---------------------------------------------------------------------------
# Mocks dos clientes externos (gRPC e SQS)
# ---------------------------------------------------------------------------


@pytest.fixture
def mock_estoque_ok() -> EstoqueClient:
    """Simula estoque com reserva sempre bem-sucedida e saldos disponíveis."""
    mock = MagicMock(spec=EstoqueClient)
    mock.check_and_reserve = AsyncMock(
        return_value=ReservaResult(sucesso=True, status=StatusReserva.CONFIRMADO, mensagem="OK")
    )
    mock.release_reserva = AsyncMock(
        return_value=ReleaseResult(sucesso=True, mensagem="Liberado")
    )

    async def _consultar(
        item_id: uuid.UUID,
        barraca_id: uuid.UUID | None = None,
    ) -> ItemEstoqueResult | None:
        return ItemEstoqueResult(
            item_id=item_id,
            nome="Item Teste",
            quantidade_disponivel=10,
            quantidade_reservada=0,
        )

    mock.consultar_item = AsyncMock(side_effect=_consultar)

    async def _alocar(
        barraca_id: uuid.UUID,
        terminal_id: uuid.UUID,
        itens,
        request_uuid: uuid.UUID,
        ttl_segundos: int = 0,
    ) -> AlocarCotaResult:
        expira = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        return AlocarCotaResult(
            sucesso=True,
            status=StatusCota.CONFIRMADO,
            mensagem="Cota alocada com sucesso",
            cotas=[
                CotaTerminalResult(
                    item_id=item_id,
                    terminal_id=terminal_id,
                    quantidade_alocada=qtd,
                    expira_em=expira,
                )
                for item_id, qtd in itens
            ],
        )

    async def _consumir(
        barraca_id: uuid.UUID,
        terminal_id: uuid.UUID,
        itens,
        pedido_id: uuid.UUID,
        request_uuid: uuid.UUID,
    ) -> ConsumoCotaResult:
        expira = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
        return ConsumoCotaResult(
            sucesso=True,
            status=StatusCota.CONFIRMADO,
            mensagem="Consumo confirmado",
            ja_processado=False,
            cotas=[
                CotaTerminalResult(
                    item_id=item_id,
                    terminal_id=terminal_id,
                    quantidade_alocada=max(0, 10 - qtd),
                    expira_em=expira,
                )
                for item_id, qtd in itens
            ],
        )

    mock.alocar_cota_terminal = AsyncMock(side_effect=_alocar)
    mock.confirmar_consumo_cota = AsyncMock(side_effect=_consumir)
    mock.devolver_ou_revogar_cota = AsyncMock(
        return_value=DevolverCotaResult(
            sucesso=True,
            status=StatusCota.CONFIRMADO,
            mensagem="Cota devolvida com sucesso",
            cotas=[],
        )
    )
    mock.listar_cotas_barraca = AsyncMock(
        return_value=ListarCotasResult(sucesso=True, cotas=[])
    )
    mock.reestocar = AsyncMock(
        return_value=ReestocarResult(
            sucesso=True,
            status=StatusReestoque.CONFIRMADO,
            mensagem="Estoque restaurado com sucesso",
            itens_restaurados=6,
        )
    )
    return mock


@pytest.fixture
def mock_estoque_insuficiente() -> EstoqueClient:
    """Simula estoque insuficiente e saldo zerado."""
    mock = MagicMock(spec=EstoqueClient)
    mock.check_and_reserve = AsyncMock(
        return_value=ReservaResult(
            sucesso=False,
            status=StatusReserva.ESTOQUE_INSUFICIENTE,
            mensagem="Sem estoque",
        )
    )
    mock.release_reserva = AsyncMock(return_value=ReleaseResult(sucesso=True, mensagem="OK"))

    async def _consultar_zerado(
        item_id: uuid.UUID,
        barraca_id: uuid.UUID | None = None,
    ) -> ItemEstoqueResult | None:
        return ItemEstoqueResult(
            item_id=item_id,
            nome="Item Sem Estoque",
            quantidade_disponivel=0,
            quantidade_reservada=0,
        )

    mock.consultar_item = AsyncMock(side_effect=_consultar_zerado)
    mock.alocar_cota_terminal = AsyncMock(
        return_value=AlocarCotaResult(
            sucesso=False,
            status=StatusCota.ESTOQUE_INSUFICIENTE,
            mensagem="Estoque insuficiente para alocação",
        )
    )
    mock.confirmar_consumo_cota = AsyncMock(
        return_value=ConsumoCotaResult(
            sucesso=False,
            status=StatusCota.COTA_INSUFICIENTE,
            mensagem="Cota insuficiente no terminal",
        )
    )
    mock.devolver_ou_revogar_cota = AsyncMock(
        return_value=DevolverCotaResult(
            sucesso=False,
            status=StatusCota.COTA_NAO_ENCONTRADA,
            mensagem="Nenhuma cota encontrada",
        )
    )
    mock.listar_cotas_barraca = AsyncMock(
        return_value=ListarCotasResult(sucesso=True, cotas=[])
    )
    mock.reestocar = AsyncMock(
        return_value=ReestocarResult(
            sucesso=False,
            status=StatusReestoque.ESTOQUE_BLOQUEADO,
            mensagem="Estoque bloqueado",
        )
    )
    return mock


@pytest.fixture
def mock_sqs() -> SQSClient:
    """Publisher SQS síncrono (fire-and-forget e fila de comandos), como em produção."""
    mock = MagicMock(spec=SQSClient)
    mock.publish_pedido_criado = MagicMock(return_value=True)
    mock.publish_comando_pedido = MagicMock(return_value=True)
    return mock


@pytest.fixture
def mock_audit() -> AuditClient:
    """Emissor de auditoria inerte por padrão nos testes de rotas."""
    mock = MagicMock(spec=AuditClient)
    mock.agendar_evento = MagicMock(return_value=None)
    mock.registrar_evento = AsyncMock(return_value=True)
    return mock


# ---------------------------------------------------------------------------
# JWT de teste
# ---------------------------------------------------------------------------

TEST_JWT_SECRET = "secret-de-teste-nao-usar-em-producao"
TEST_VENDEDOR_ID = uuid.uuid4()


def make_test_token(
    vendedor_id: uuid.UUID = TEST_VENDEDOR_ID,
    expired: bool = False,
    secret: str = TEST_JWT_SECRET,
    role: str | None = "BARRACA",
    barraca_id: uuid.UUID | None = BARRACA_PADRAO_ID,
    incluir_barraca_id: bool = True,
    loja_id: uuid.UUID | None = None,
    email: str | None = None,
    nome: str | None = None,
    oauth_provider: str | None = None,
    auth_method: str | None = None,
) -> str:
    exp = datetime.now(timezone.utc) + (timedelta(seconds=-1) if expired else timedelta(hours=1))
    claims: dict[str, object] = {"sub": str(vendedor_id), "exp": exp}
    if role is not None:
        claims["role"] = role
    if incluir_barraca_id and barraca_id is not None and role not in ("ADMIN", "LOJA"):
        claims["barraca_id"] = str(barraca_id)
    if loja_id is not None:
        claims["loja_id"] = str(loja_id)
    if email is not None:
        claims["email"] = email
    if nome is not None:
        claims["nome"] = nome
    if oauth_provider is not None:
        claims["oauth_provider"] = oauth_provider
    if auth_method is not None:
        claims["auth_method"] = auth_method
    return jwt.encode(claims, secret, algorithm="HS256")


# ---------------------------------------------------------------------------
# AsyncClient com overrides (banco de teste + clientes mockados)
# ---------------------------------------------------------------------------


def _configurar_overrides(
    db_session: AsyncSession,
    estoque: EstoqueClient,
    sqs: SQSClient,
    monkeypatch: pytest.MonkeyPatch,
    audit: AuditClient | None = None,
) -> None:
    """Aponta as dependências do app para o banco de teste e os mocks informados."""
    # monkeypatch em vez de mutar o objeto global: o valor é restaurado no fim do teste.
    monkeypatch.setattr(settings, "jwt_secret", TEST_JWT_SECRET, raising=True)

    async def _override_get_db() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    app.dependency_overrides[get_db] = _override_get_db
    # GET /pedidos usa a sessão de leitura (#96); no harness SQLite ela é o
    # mesmo banco de teste, sem réplica física.
    app.dependency_overrides[get_read_db] = _override_get_db
    app.dependency_overrides[get_estoque_client] = lambda: estoque
    app.dependency_overrides[get_sqs_client] = lambda: sqs
    if audit is not None:
        app.dependency_overrides[get_audit_client] = lambda: audit


@pytest_asyncio.fixture
async def client(
    db_session: AsyncSession,
    mock_estoque_ok: EstoqueClient,
    mock_sqs: SQSClient,
    mock_audit: AuditClient,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[AsyncClient, None]:
    """HTTP client com banco de teste e estoque respondendo com sucesso."""
    _configurar_overrides(db_session, mock_estoque_ok, mock_sqs, monkeypatch, audit=mock_audit)

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as ac:
        yield ac

    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def client_estoque_insuficiente(
    db_session: AsyncSession,
    mock_estoque_insuficiente: EstoqueClient,
    mock_sqs: SQSClient,
    mock_audit: AuditClient,
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[AsyncClient, None]:
    """HTTP client com estoque recusando a reserva por saldo insuficiente."""
    _configurar_overrides(
        db_session, mock_estoque_insuficiente, mock_sqs, monkeypatch, audit=mock_audit
    )

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as ac:
        yield ac

    app.dependency_overrides.clear()
