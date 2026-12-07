/* Cliente HTTP REST do CaixaNaMao PWA (URL configuravel em runtime + headers de rastreio) */

import { gerarUUID, getApiBaseUrl } from "./db.js";
import { mockRequest } from "./mock_backend.js";

const estadoRede = {
  modoOfflineForcado: false,
  modoDemoLocal: false,
  token: null,
  terminalId: null,
};

export function configurarClienteApi({ modoOfflineForcado, modoDemoLocal, token, terminalId }) {
  if (typeof modoOfflineForcado === "boolean") estadoRede.modoOfflineForcado = modoOfflineForcado;
  if (typeof modoDemoLocal === "boolean") estadoRede.modoDemoLocal = modoDemoLocal;
  if (token !== undefined) estadoRede.token = token;
  if (terminalId !== undefined) estadoRede.terminalId = terminalId;
}

export function isOffline() {
  return !navigator.onLine || estadoRede.modoOfflineForcado;
}

async function request(method, path, body = null, { idempotencyKey = null, requireOnline = true } = {}) {
  const correlationId = gerarUUID();

  if (requireOnline && isOffline()) {
    throw { status: 0, offline: true, message: "Dispositivo em modo offline." };
  }

  if (estadoRede.modoDemoLocal) {
    return mockRequest({
      method,
      path,
      body,
      token: estadoRede.token,
      correlationId,
    });
  }

  const baseUrl = await getApiBaseUrl();
  const headers = {
    "Content-Type": "application/json",
    "X-Correlation-ID": correlationId,
    "X-Request-ID": gerarUUID(),
  };

  if (estadoRede.token) {
    headers["Authorization"] = `Bearer ${estadoRede.token}`;
  }
  if (estadoRede.terminalId && !path.startsWith("/auth")) {
    headers["X-Terminal-ID"] = estadoRede.terminalId;
  }
  if (idempotencyKey) {
    headers["Idempotency-Key"] = idempotencyKey;
  }

  let response;
  try {
    response = await fetch(`${baseUrl}${path}`, {
      method,
      headers,
      body: body !== null ? JSON.stringify(body) : undefined,
    });
  } catch (err) {
    throw { status: 0, offline: true, message: `Falha de rede ao acessar ${baseUrl}: ${err.message}` };
  }

  const respCorrelation = response.headers.get("X-Correlation-ID") || correlationId;
  let data = null;
  try {
    data = await response.json();
  } catch {
    data = null;
  }

  if (!response.ok) {
    const detalhe = (data && (data.detail || data.mensagem || data.message)) || `HTTP ${response.status}`;
    throw { status: response.status, correlationId: respCorrelation, data, message: detalhe };
  }

  return { status: response.status, correlationId: respCorrelation, data };
}

export const api = {
  checkHealth: () => request("GET", "/health"),
  login: (login, senha) => request("POST", "/auth/login", { login, senha }),
  getMe: () => request("GET", "/auth/me"),
  oauthIniciarLogin: (provider, { codeChallenge, redirectUri }) => {
    const params = new URLSearchParams({
      code_challenge: codeChallenge,
      code_challenge_method: "S256",
      redirect_uri: redirectUri,
    });
    return request("GET", `/auth/oauth/${encodeURIComponent(provider)}/login?${params.toString()}`);
  },
  oauthCallback: (provider, { code, state, codeVerifier, redirectUri }) =>
    request("POST", `/auth/oauth/${encodeURIComponent(provider)}/callback`, {
      code,
      state,
      code_verifier: codeVerifier,
      redirect_uri: redirectUri,
    }),
  listarAuditoria: (filtros = {}) => {
    const params = new URLSearchParams();
    for (const [chave, valor] of Object.entries(filtros)) {
      if (valor !== null && valor !== undefined && String(valor).trim() !== "") {
        params.set(chave, String(valor).trim());
      }
    }
    const qs = params.toString();
    return request("GET", `/audit/acoes${qs ? `?${qs}` : ""}`);
  },
  listarProdutos: () => request("GET", "/produtos"),
  listarCotasTerminal: (terminalId) => request("GET", `/estoque/cotas/${terminalId}`),
  alocarCota: (terminalId, itens) =>
    request("POST", "/estoque/cotas/alocar", { terminal_id: terminalId, itens }, { idempotencyKey: gerarUUID() }),
  devolverCota: (terminalId, itens = []) =>
    request("POST", "/estoque/cotas/devolver", { terminal_id: terminalId, itens }, { idempotencyKey: gerarUUID() }),
  sincronizarVendasOffline: (payload) =>
    request("POST", "/pedidos/sincronizar-offline", payload, { idempotencyKey: gerarUUID() }),
  adminListarBarracas: () => request("GET", "/auth/admin/barracas"),
  adminCriarBarraca: (payload) => request("POST", "/auth/admin/barracas", payload),
  adminAlterarStatusBarraca: (barracaId, ativa) =>
    request("PATCH", `/auth/admin/barracas/${barracaId}/status`, { ativa }),
  adminResetarSenhaBarraca: (barracaId, senhaNova) =>
    request("POST", `/auth/admin/barracas/${barracaId}/reset-senha`, { senha_nova: senhaNova }),
  adminListarCotasBarraca: (barracaId) => request("GET", `/admin/barracas/${barracaId}/cotas`),
  adminRevogarCotaTerminal: (barracaId, terminalId, itens = []) =>
    request(
      "POST",
      `/admin/barracas/${barracaId}/cotas/${terminalId}/revogar`,
      itens.length ? { itens } : {},
      { idempotencyKey: gerarUUID() }
    ),
};
