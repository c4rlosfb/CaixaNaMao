"""Fixtures compartilhadas do servico-autenticacao.

Os testes usam a **API real** (FastAPI + SQLite async + alembic-free create_all) e
só o banco é redirecionado — o contrato testado é o que roda em produção.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import AsyncGenerator

# Configuração de teste precisa estar no ambiente ANTES de importar app.main:
# o CORSMiddleware lê as origens na criação do app.
os.environ.setdefault("JWT_SECRET", "secret-de-teste-nao-usar-em-producao")
os.environ.setdefault("SENHA_BCRYPT_ROUNDS", "4")
os.environ.setdefault("CORS_ALLOWED_ORIGINS", "https://pwa.exemplo.com,http://localhost:3000")
os.environ.setdefault("OAUTH_REDIRECT_URI", "https://pwa.exemplo.com/")
os.environ.setdefault(
    "OAUTH_ALLOWED_REDIRECT_URIS",
    "https://pwa.exemplo.com/,http://localhost:3000/",
)
os.environ.setdefault("INTERNAL_AUDIT_TOKEN", "internal-audit-test")

import jwt  # noqa: E402
import pytest  # noqa: E402
import pytest_asyncio  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from app.config import settings  # noqa: E402
from app.db import get_read_session  # noqa: E402
from app.deps import get_sessao  # noqa: E402
from app.main import app  # noqa: E402
from app.models.base import Base  # noqa: E402
from app.models.entities import Barraca, Loja, Usuario  # noqa: E402
from app.security import hash_senha  # noqa: E402
from app.tenancy import LOJA_PADRAO_ID, LOJA_PADRAO_NOME, LOJA_PADRAO_SLUG  # noqa: E402
from app.utils import utcnow  # noqa: E402

TEST_JWT_SECRET = "secret-de-teste-nao-usar-em-producao"
SENHA_ADMIN = "admin-teste-123"
SENHA_BARRACA = "barraca-teste-123"


@pytest.fixture(scope="session")
def sqlite_url(tmp_path_factory) -> str:
    caminho = tmp_path_factory.mktemp("db") / "autenticacao_test.db"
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


@pytest.fixture(autouse=True)
def configuracao_de_teste(monkeypatch: pytest.MonkeyPatch) -> None:
    """Segredos e custo de bcrypt baixos, sem tocar no ambiente do processo."""
    monkeypatch.setattr(settings, "jwt_secret", TEST_JWT_SECRET)
    monkeypatch.setattr(settings, "jwt_algorithm", "HS256")
    monkeypatch.setattr(settings, "senha_bcrypt_rounds", 4)
    monkeypatch.setattr(settings, "access_token_expire_minutes", 15)
    monkeypatch.setattr(settings, "refresh_token_expire_days", 7)
    monkeypatch.setattr(settings, "oauth_provider", "google")
    monkeypatch.setattr(settings, "oauth_client_id", "")
    monkeypatch.setattr(settings, "oauth_client_secret", "")
    monkeypatch.setattr(settings, "oauth_google_client_id", "google-client-teste")
    monkeypatch.setattr(settings, "oauth_google_client_secret", "google-secret-teste")
    monkeypatch.setattr(settings, "oauth_github_client_id", "github-client-teste")
    monkeypatch.setattr(settings, "oauth_github_client_secret", "github-secret-teste")
    monkeypatch.setattr(settings, "oauth_redirect_uri", "https://pwa.exemplo.com/")
    monkeypatch.setattr(
        settings,
        "oauth_allowed_redirect_uris",
        "https://pwa.exemplo.com/,http://localhost:3000/",
    )
    monkeypatch.setattr(settings, "oauth_admin_emails", "")
    monkeypatch.setattr(settings, "oauth_state_ttl_segundos", 600)
    monkeypatch.setattr(settings, "internal_audit_token", "internal-audit-test")
    monkeypatch.setattr(
        settings,
        "oauth_google_authorize_url",
        "https://accounts.google.com/o/oauth2/v2/auth",
    )
    monkeypatch.setattr(settings, "oauth_google_token_url", "https://oauth2.googleapis.com/token")
    monkeypatch.setattr(
        settings,
        "oauth_google_userinfo_url",
        "https://openidconnect.googleapis.com/v1/userinfo",
    )
    monkeypatch.setattr(settings, "oauth_github_authorize_url", "https://github.com/login/oauth/authorize")
    monkeypatch.setattr(settings, "oauth_github_token_url", "https://github.com/login/oauth/access_token")
    monkeypatch.setattr(settings, "oauth_github_userinfo_url", "https://api.github.com/user")
    monkeypatch.setattr(settings, "oauth_github_emails_url", "https://api.github.com/user/emails")


@pytest_asyncio.fixture
async def client(session_factory) -> AsyncGenerator[AsyncClient, None]:
    """HTTP client apontando as dependências para o banco de teste."""

    async def _override_sessao() -> AsyncGenerator:
        async with session_factory() as sessao:
            try:
                yield sessao
                await sessao.commit()
            except Exception:
                await sessao.rollback()
                raise

    app.dependency_overrides[get_sessao] = _override_sessao
    # GET /audit/acoes usa a sessão de leitura (#96); nos testes ela aponta para
    # o mesmo SQLite, exercitando o contrato sem réplica física.
    app.dependency_overrides[get_read_session] = _override_sessao
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as ac:
        yield ac
    app.dependency_overrides.clear()


@pytest_asyncio.fixture
async def dados(session_factory) -> dict:
    """Cenário base: admin, duas barracas ativas, uma inativa e um usuário inativo.

    Todas as barracas pertencem à loja padrão (hierarquia v2); as credenciais
    LOJA são criadas pelos testes que exercitam o isolamento entre lojas.
    """
    async with session_factory() as sessao:
        loja = Loja(
            id=LOJA_PADRAO_ID,
            nome=LOJA_PADRAO_NOME,
            slug=LOJA_PADRAO_SLUG,
            ativa=True,
        )
        admin = Usuario(
            nome="Login Mestre",
            login="admin",
            senha_hash=hash_senha(SENHA_ADMIN),
            role="ADMIN",
            barraca_id=None,
            ativo=True,
        )
        barraca01 = Barraca(nome="Barraca 01", ativa=True, loja_id=LOJA_PADRAO_ID)
        barraca02 = Barraca(nome="Barraca 02", ativa=True, loja_id=LOJA_PADRAO_ID)
        barraca_inativa = Barraca(
            nome="Barraca 03", ativa=False, loja_id=LOJA_PADRAO_ID
        )
        sessao.add_all([loja, admin, barraca01, barraca02, barraca_inativa])
        await sessao.flush()

        user01 = Usuario(
            nome="Barraca 01",
            login="barraca01",
            senha_hash=hash_senha(SENHA_BARRACA),
            role="BARRACA",
            barraca_id=barraca01.id,
            ativo=True,
        )
        user02 = Usuario(
            nome="Barraca 02",
            login="barraca02",
            senha_hash=hash_senha(SENHA_BARRACA),
            role="BARRACA",
            barraca_id=barraca02.id,
            ativo=True,
        )
        user_inativo = Usuario(
            nome="Barraca Inativa",
            login="barraca03",
            senha_hash=hash_senha(SENHA_BARRACA),
            role="BARRACA",
            barraca_id=barraca_inativa.id,
            ativo=True,
        )
        usuario_desativado = Usuario(
            nome="Credencial Desativada",
            login="desativado",
            senha_hash=hash_senha(SENHA_BARRACA),
            role="BARRACA",
            barraca_id=barraca02.id,
            ativo=False,
        )
        sessao.add_all([user01, user02, user_inativo, usuario_desativado])
        await sessao.commit()

        return {
            "admin_id": admin.id,
            "loja_id": loja.id,
            "barraca01_id": barraca01.id,
            "barraca02_id": barraca02.id,
            "barraca_inativa_id": barraca_inativa.id,
            "user01_id": user01.id,
            "user02_id": user02.id,
        }


# ---------------------------------------------------------------------------
# Helpers de token
# ---------------------------------------------------------------------------


def token_manual(claims: dict, *, secret: str = TEST_JWT_SECRET) -> str:
    """Monta um JWT com claims arbitrários (para casos de borda)."""
    return jwt.encode(claims, secret, algorithm="HS256")


def claims_base(
    usuario_id: uuid.UUID,
    role: str,
    barraca_id: uuid.UUID | None = None,
    loja_id: uuid.UUID | None = None,
) -> dict:
    claims = {
        "sub": str(usuario_id),
        "role": role,
        "barraca_id": str(barraca_id) if barraca_id else None,
        "iat": utcnow(),
        "exp": utcnow(),
        "jti": str(uuid.uuid4()),
    }
    if loja_id is not None:
        claims["loja_id"] = str(loja_id)
    return claims


async def fazer_login(client: AsyncClient, login: str, senha: str) -> dict:
    """Executa o login e devolve o JSON (asserta 200 por padrão)."""
    resposta = await client.post("/auth/login", json={"login": login, "senha": senha})
    assert resposta.status_code == 200, resposta.text
    return resposta.json()


def autorizacao(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}
