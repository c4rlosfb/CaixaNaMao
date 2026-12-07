"""Cliente OAuth 2.0 (Authorization Code + PKCE) usado pelo servico-autenticacao.

O fluxo é deliberadamente enxuto (ADR-011): o PWA cria o ``code_verifier`` e o
``code_challenge`` S256; este módulo apenas monta a URL de autorização, troca o
``code`` no backend (o ``client_secret`` nunca sai do servidor) e normaliza o
perfil do Google/GitHub. Nenhuma biblioteca de Identity Provider é embarcada.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import re
import secrets
import uuid
from dataclasses import dataclass
from urllib.parse import urlencode, urlsplit

import httpx

from app.config import settings

PROVEDORES_SUPORTADOS = frozenset({"google", "github"})
_REGEX_CODE_VERIFIER = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")


class OAuthError(Exception):
    """Erro base do fluxo OAuth (nunca carrega tokens/segredos)."""


class OAuthValidationError(OAuthError):
    """Entrada inválida do cliente (provider, redirect_uri, PKCE...)."""


class OAuthConfigError(OAuthError):
    """Provedor sem client_id/client_secret configurado."""


class OAuthProviderError(OAuthError):
    """Falha de comunicação/resposta do provedor externo."""


@dataclass(frozen=True)
class ProvedorOAuth:
    nome: str
    client_id: str
    client_secret: str
    authorize_url: str
    token_url: str
    userinfo_url: str
    scope: str


@dataclass(frozen=True)
class PerfilOAuth:
    provider: str
    sub: str
    email: str | None
    nome: str | None
    avatar_url: str | None


def config_do_provedor(nome: str) -> ProvedorOAuth:
    nome = (nome or "").strip().lower()
    if nome not in PROVEDORES_SUPORTADOS:
        raise OAuthValidationError(f"Provedor OAuth não suportado: {nome!r}")

    prefixo = f"oauth_{nome}_"
    client_id = (getattr(settings, f"{prefixo}client_id") or "").strip()
    client_secret = (getattr(settings, f"{prefixo}client_secret") or "").strip()
    # Compatibilidade com o contrato original da issue (OAUTH_CLIENT_ID/SECRET):
    # as variáveis genéricas valem para o provedor default configurado.
    if nome == settings.oauth_provider.strip().lower():
        client_id = client_id or settings.oauth_client_id.strip()
        client_secret = client_secret or settings.oauth_client_secret.strip()

    if not client_id or not client_secret:
        raise OAuthConfigError(
            f"OAuth do provedor '{nome}' não configurado "
            f"(defina OAUTH_{nome.upper()}_CLIENT_ID/SECRET no .env)"
        )

    return ProvedorOAuth(
        nome=nome,
        client_id=client_id,
        client_secret=client_secret,
        authorize_url=getattr(settings, f"{prefixo}authorize_url"),
        token_url=getattr(settings, f"{prefixo}token_url"),
        userinfo_url=getattr(settings, f"{prefixo}userinfo_url"),
        scope=getattr(settings, f"{prefixo}scope"),
    )


def gerar_state() -> str:
    """Gera um state anti-CSRF com 256 bits de entropia."""
    return secrets.token_urlsafe(32)


def validar_code_verifier(code_verifier: str) -> None:
    """Valida o formato RFC 7636 do code_verifier (43–128 chars unreserved)."""
    if not _REGEX_CODE_VERIFIER.fullmatch(code_verifier or ""):
        raise OAuthValidationError("code_verifier fora do formato RFC 7636")


def calcular_code_challenge(code_verifier: str) -> str:
    """Calcula o code_challenge S256 (Base64URL sem padding)."""
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def pkce_confere(code_verifier: str, code_challenge: str) -> bool:
    """Compara o challenge esperado em tempo constante."""
    try:
        calculado = calcular_code_challenge(code_verifier)
    except (UnicodeEncodeError, ValueError):
        return False
    return hmac.compare_digest(calculado, code_challenge)


def validar_redirect_uri(redirect_uri: str | None) -> str:
    """Valida a redirect URI contra a allowlist/esquema seguro (fail-closed).

    O PWA é hospedado em HTTPS (ou localhost durante o desenvolvimento).
    Quando `OAUTH_ALLOWED_REDIRECT_URIS` estiver vazia, faz fallback fechado
    para `OAUTH_REDIRECT_URI` (nunca libera URLs arbitrárias).
    """
    uri = (redirect_uri or settings.oauth_redirect_uri or "").strip()
    if not uri:
        raise OAuthValidationError("redirect_uri não configurada")

    padrao = (settings.oauth_redirect_uri or "").strip()
    permitidas = settings.oauth_allowed_redirect_uris_list or ([padrao] if padrao else [])
    if not permitidas or uri not in permitidas:
        raise OAuthValidationError("redirect_uri não está na allowlist")

    partes = urlsplit(uri)
    if partes.username or partes.password or partes.fragment:
        raise OAuthValidationError("redirect_uri inválida")
    if partes.scheme not in {"https", "http"} or not partes.hostname:
        raise OAuthValidationError("redirect_uri deve usar https (ou http em localhost)")
    if partes.scheme == "http" and partes.hostname not in {"localhost", "127.0.0.1"}:
        raise OAuthValidationError("redirect_uri http só é permitida em localhost")
    return uri


def montar_url_autorizacao(
    *,
    provider: str,
    state: str,
    code_challenge: str,
    redirect_uri: str,
) -> str:
    """Monta a URL de autorização do Google/GitHub com PKCE S256."""
    config = config_do_provedor(provider)
    parametros = {
        "client_id": config.client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": config.scope,
        "state": state,
        "code_challenge": code_challenge,
        "code_challenge_method": "S256",
    }
    if config.nome == "google":
        parametros["access_type"] = "online"
        parametros["prompt"] = "select_account"
    elif config.nome == "github":
        parametros["allow_signup"] = "true"
    return f"{config.authorize_url}?{urlencode(parametros)}"


def criar_cliente_http() -> httpx.AsyncClient:
    """Cria o cliente HTTP do provedor; testes substituem por MockTransport."""
    return httpx.AsyncClient(timeout=settings.oauth_http_timeout_segundos)


async def trocar_codigo_por_token(
    *,
    provider: str,
    code: str,
    code_verifier: str,
    redirect_uri: str,
) -> str:
    """Troca o authorization code por um access token no backend do provedor."""
    config = config_do_provedor(provider)
    dados = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": redirect_uri,
        "client_id": config.client_id,
        "client_secret": config.client_secret,
        "code_verifier": code_verifier,
    }
    headers = {"Accept": "application/json"}
    try:
        async with criar_cliente_http() as cliente:
            resposta = await cliente.post(config.token_url, data=dados, headers=headers)
    except httpx.HTTPError as exc:
        raise OAuthProviderError("Falha de rede ao trocar o code pelo token") from exc

    if resposta.status_code >= 400:
        raise OAuthProviderError("O provedor recusou a troca do code pelo token")
    try:
        payload = resposta.json()
    except ValueError as exc:
        raise OAuthProviderError("Resposta inválida do provedor ao trocar o code") from exc

    if payload.get("error"):
        # Não propague error_description cru: pode conter detalhes internos.
        raise OAuthProviderError("O provedor recusou a autorização")
    access_token = payload.get("access_token")
    if not isinstance(access_token, str) or not access_token:
        raise OAuthProviderError("O provedor não retornou access_token")
    return access_token


async def _obter_email_github(cliente: httpx.AsyncClient, headers: dict[str, str]) -> str | None:
    """Busca o e-mail primário verificado no GitHub (scope user:email)."""
    try:
        resposta = await cliente.get(settings.oauth_github_emails_url, headers=headers)
    except httpx.HTTPError as exc:
        raise OAuthProviderError("Falha ao consultar os e-mails do GitHub") from exc
    if resposta.status_code >= 400:
        raise OAuthProviderError("GitHub não autorizou a leitura do e-mail")
    try:
        emails = resposta.json()
    except ValueError as exc:
        raise OAuthProviderError("Resposta inválida de e-mails do GitHub") from exc
    if not isinstance(emails, list):
        return None
    verificados = [
        item
        for item in emails
        if isinstance(item, dict) and item.get("verified") and item.get("email")
    ]
    primarios = [item for item in verificados if item.get("primary")]
    escolhido = (primarios or verificados or [None])[0]
    return str(escolhido["email"]).strip().lower() if escolhido else None


async def obter_perfil(*, provider: str, access_token: str) -> PerfilOAuth:
    """Consulta o userinfo do provedor e normaliza a identidade do operador."""
    config = config_do_provedor(provider)
    headers = {
        "Authorization": f"Bearer {access_token}",
        "Accept": "application/json",
        "User-Agent": "CaixaNaMao/1.0",
    }
    try:
        async with criar_cliente_http() as cliente:
            resposta = await cliente.get(config.userinfo_url, headers=headers)
            if resposta.status_code >= 400:
                raise OAuthProviderError("O provedor recusou a consulta do perfil")
            try:
                dados = resposta.json()
            except ValueError as exc:
                raise OAuthProviderError("Resposta inválida do userinfo do provedor") from exc

            if config.nome == "google":
                if not isinstance(dados, dict):
                    raise OAuthProviderError("Perfil Google inválido")
                if dados.get("email_verified") is not True:
                    raise OAuthProviderError("O Google não confirmou o e-mail do operador")
                sub = str(dados.get("sub") or "").strip()
                email = str(dados.get("email") or "").strip().lower() or None
                nome = str(dados.get("name") or "").strip() or None
                avatar = str(dados.get("picture") or "").strip() or None
            else:
                if not isinstance(dados, dict):
                    raise OAuthProviderError("Perfil GitHub inválido")
                sub = str(dados.get("id") or "").strip()
                # O e-mail público do /user pode não ser verificado; a lista
                # /user/emails (scope user:email) é a fonte confiável.
                email = await _obter_email_github(cliente, headers)
                nome = str(dados.get("name") or dados.get("login") or "").strip() or None
                avatar = str(dados.get("avatar_url") or "").strip() or None
    except httpx.HTTPError as exc:
        raise OAuthProviderError("Falha de rede ao consultar o perfil do provedor") from exc

    if not sub:
        raise OAuthProviderError("O provedor não retornou o identificador do operador")
    if not email:
        raise OAuthProviderError(
            "O provedor não retornou um e-mail verificado; autorize o escopo de e-mail"
        )
    return PerfilOAuth(
        provider=config.nome,
        sub=sub,
        email=email,
        nome=(nome or email)[:120],
        avatar_url=avatar,
    )


def oauth_user_login(provider: str, sub: str) -> str:
    """Gera um login local único e <= 80 chars para uma identidade OAuth."""
    base = f"{provider}:{sub}"
    if len(base) <= 80:
        return base
    digest = hashlib.sha256(base.encode("utf-8")).hexdigest()[:32]
    return f"{provider}:{digest}"


def uuid_ou_none(valor: str | None) -> uuid.UUID | None:
    """Converte um UUID textual em UUID, devolvendo None quando inválido."""
    if not valor:
        return None
    try:
        return uuid.UUID(str(valor))
    except (ValueError, AttributeError, TypeError):
        return None
