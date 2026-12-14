/* Cliente HTTP REST do CaixaNaMao PWA (URL configuravel em runtime + headers de rastreio) */

import { gerarUUID, getApiBaseUrl } from "./db.js";
import { mockRequest } from "./mock_backend.js";

const estadoRede = {
  modoOfflineForcado: false,
  modoDemoLocal: false,
  token: null,
  refreshToken: null,
  terminalId: null,
  onTokenRefreshed: null,
  onAuthExpired: null,
  sessaoVersao: 0,
};

let refreshEmAndamento = null;

export function configurarClienteApi({
  modoOfflineForcado,
  modoDemoLocal,
  token,
  refreshToken,
  terminalId,
  onTokenRefreshed,
  onAuthExpired,
}) {
  if (typeof modoOfflineForcado === "boolean") estadoRede.modoOfflineForcado = modoOfflineForcado;
  if (typeof modoDemoLocal === "boolean") estadoRede.modoDemoLocal = modoDemoLocal;
  const alterouAuth =
    (token !== undefined && token !== estadoRede.token) ||
    (refreshToken !== undefined && refreshToken !== estadoRede.refreshToken);
  if (token !== undefined) estadoRede.token = token;
  if (refreshToken !== undefined) estadoRede.refreshToken = refreshToken;
  if (alterouAuth) {
    estadoRede.sessaoVersao += 1;
    if (!estadoRede.token && !estadoRede.refreshToken) {
      refreshEmAndamento = null;
    }
  }
  if (terminalId !== undefined) estadoRede.terminalId = terminalId;
  if (onTokenRefreshed !== undefined) estadoRede.onTokenRefreshed = onTokenRefreshed;
  if (onAuthExpired !== undefined) estadoRede.onAuthExpired = onAuthExpired;
}

export function isOffline() {
  return !navigator.onLine || estadoRede.modoOfflineForcado;
}

async function notificarSessaoExpirada(versaoEsperada) {
  if (versaoEsperada !== estadoRede.sessaoVersao) return;
  estadoRede.sessaoVersao += 1;
  estadoRede.token = null;
  estadoRede.refreshToken = null;
  refreshEmAndamento = null;
  if (typeof estadoRede.onAuthExpired === "function") {
    await estadoRede.onAuthExpired();
  }
}

async function tentarRenovarToken() {
  if (!estadoRede.refreshToken) return false;
  if (refreshEmAndamento) return refreshEmAndamento;

  const versaoInicio = estadoRede.sessaoVersao;
  const refreshTokenAtual = estadoRede.refreshToken;
  let promessaAtual = null;

  promessaAtual = (async () => {
    try {
      let data = null;
      let statusCode = 0;

      if (estadoRede.modoDemoLocal) {
        const resp = await mockRequest({
          method: "POST",
          path: "/auth/refresh",
          body: { refresh_token: refreshTokenAtual },
          token: null,
          correlationId: gerarUUID(),
        });
        statusCode = resp.status;
        data = resp.data;
      } else {
        const baseUrl = await getApiBaseUrl();
        const resp = await fetch(`${baseUrl}/auth/refresh`, {
          method: "POST",
          headers: {
            "Content-Type": "application/json",
            "X-Correlation-ID": gerarUUID(),
            "X-Request-ID": gerarUUID(),
          },
          body: JSON.stringify({ refresh_token: refreshTokenAtual }),
        });
        statusCode = resp.status;
        try {
          data = await resp.json();
        } catch {
          data = null;
        }
      }

      // Se houve logout ou nova autenticação enquanto o refresh estava em voo, descarta o resultado.
      if (versaoInicio !== estadoRede.sessaoVersao) {
        return false;
      }

      if (statusCode >= 200 && statusCode < 300 && data?.access_token) {
        estadoRede.token = data.access_token;
        if (data.refresh_token) {
          estadoRede.refreshToken = data.refresh_token;
        }
        if (typeof estadoRede.onTokenRefreshed === "function") {
          await estadoRede.onTokenRefreshed(data);
        }
        return versaoInicio === estadoRede.sessaoVersao;
      }

      if (statusCode === 401 || statusCode === 403) {
        await notificarSessaoExpirada(versaoInicio);
      }
      return false;
    } catch (err) {
      if (versaoInicio === estadoRede.sessaoVersao && err && (err.status === 401 || err.status === 403)) {
        await notificarSessaoExpirada(versaoInicio);
      }
      return false;
    } finally {
      if (refreshEmAndamento === promessaAtual) {
        refreshEmAndamento = null;
      }
    }
  })();

  refreshEmAndamento = promessaAtual;
  return promessaAtual;
}

async function request(
  method,
  path,
  body = null,
  { idempotencyKey = null, requireOnline = true, _isRetry = false } = {}
) {
  const correlationId = gerarUUID();
  const versaoRequisicao = estadoRede.sessaoVersao;

  if (requireOnline && isOffline()) {
    throw { status: 0, offline: true, message: "Dispositivo em modo offline." };
  }

  if (estadoRede.modoDemoLocal) {
    try {
      return await mockRequest({
        method,
        path,
        body,
        token: estadoRede.token,
        correlationId,
      });
    } catch (err) {
      if (err?.status === 401 && !path.startsWith("/auth/")) {
        if (!_isRetry && estadoRede.refreshToken) {
          const renovado = await tentarRenovarToken();
          if (renovado && versaoRequisicao === estadoRede.sessaoVersao) {
            return request(method, path, body, { idempotencyKey, requireOnline, _isRetry: true });
          }
          throw { status: 401, authExpired: true, message: "Sessão expirada. Faça login novamente." };
        }
        if (versaoRequisicao === estadoRede.sessaoVersao && (estadoRede.token || estadoRede.refreshToken || _isRetry)) {
          await notificarSessaoExpirada(versaoRequisicao);
        }
        throw { status: 401, authExpired: true, message: "Sessão expirada. Faça login novamente." };
      }
      throw err;
    }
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
    if (response.status === 401 && !path.startsWith("/auth/")) {
      if (!_isRetry && estadoRede.refreshToken) {
        const renovado = await tentarRenovarToken();
        if (renovado && versaoRequisicao === estadoRede.sessaoVersao) {
          return request(method, path, body, { idempotencyKey, requireOnline, _isRetry: true });
        }
        throw {
          status: 401,
          authExpired: true,
          correlationId: respCorrelation,
          data,
          message: "Sessão expirada. Faça login novamente.",
        };
      }
      if (versaoRequisicao === estadoRede.sessaoVersao && (estadoRede.token || estadoRede.refreshToken || _isRetry)) {
        await notificarSessaoExpirada(versaoRequisicao);
      }
      throw {
        status: 401,
        authExpired: true,
        correlationId: respCorrelation,
        data,
        message: "Sessão expirada. Faça login novamente.",
      };
    }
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
  listarProdutos: (barracaId = null) =>
    request("GET", barracaId ? `/produtos?barraca_id=${encodeURIComponent(barracaId)}` : "/produtos"),
  listarPedidos: ({ barracaId = null, limit = 100, offset = 0 } = {}) => {
    const params = new URLSearchParams({ limit: String(limit), offset: String(offset) });
    if (barracaId) params.set("barraca_id", String(barracaId));
    return request("GET", `/pedidos?${params.toString()}`);
  },
  listarCotasTerminal: (terminalId) => request("GET", `/estoque/cotas/${terminalId}`),
  alocarCota: (terminalId, itens) =>
    request("POST", "/estoque/cotas/alocar", { terminal_id: terminalId, itens }, { idempotencyKey: gerarUUID() }),
  devolverCota: (terminalId, itens = []) =>
    request("POST", "/estoque/cotas/devolver", { terminal_id: terminalId, itens }, { idempotencyKey: gerarUUID() }),
  sincronizarVendasOffline: (payload) =>
    request("POST", "/pedidos/sincronizar-offline", payload, { idempotencyKey: gerarUUID() }),
  criarPedidoAsync: (itens, idempotencyKey = gerarUUID()) =>
    request("POST", "/pedidos/async", { itens }, { idempotencyKey }),
  consultarPedido: (pedidoId) => request("GET", `/pedidos/${encodeURIComponent(pedidoId)}`),
  abrirStreamPedidoEventos: async (pedidoId, { onStatus, onTerminal, onErro } = {}) => {
    let encerrado = false;
    let source = null;
    let pollTimer = null;

    const fechar = () => {
      encerrado = true;
      if (source) {
        try {
          source.close();
        } catch {
          // ignore
        }
        source = null;
      }
      if (pollTimer) {
        clearTimeout(pollTimer);
        pollTimer = null;
      }
    };

    const iniciarPollingFallback = (tentativa = 0) => {
      if (encerrado) return;
      if (tentativa >= 20) {
        fechar();
        onErro?.("Tempo limite aguardando confirmação do pedido na fila SQS.");
        return;
      }
      pollTimer = setTimeout(async () => {
        if (encerrado) return;
        try {
          const resp = await request("GET", `/pedidos/${encodeURIComponent(pedidoId)}`);
          const dados = resp?.data || {};
          if (dados.status && dados.status !== "ENFILEIRADO") {
            fechar();
            onTerminal?.({ ...dados, pedido_id: dados.id || pedidoId, origem: "polling" });
            return;
          }
        } catch (err) {
          if (err?.status && err.status !== 404) {
            fechar();
            onErro?.(err.message || "Falha ao consultar status do pedido.");
            return;
          }
        }
        iniciarPollingFallback(tentativa + 1);
      }, 1000);
    };

    if (estadoRede.modoDemoLocal) {
      onStatus?.({ pedido_id: pedidoId, status: "ENFILEIRADO", origem: "sse" });
      pollTimer = setTimeout(async () => {
        if (encerrado) return;
        try {
          const resp = await request("GET", `/pedidos/${encodeURIComponent(pedidoId)}`);
          const dados = resp?.data || {};
          fechar();
          onTerminal?.({ ...dados, pedido_id: dados.id || pedidoId, origem: "sse" });
        } catch (err) {
          fechar();
          onErro?.(err?.message || "Falha ao confirmar pedido assíncrono (Demo).");
        }
      }, 650);
      return fechar;
    }

    if (typeof EventSource === "undefined") {
      iniciarPollingFallback(0);
      return fechar;
    }

    const baseUrl = await getApiBaseUrl();
    const qs = new URLSearchParams();
    if (estadoRede.token) {
      qs.set("access_token", estadoRede.token);
    }
    const url = `${baseUrl}/pedidos/${encodeURIComponent(pedidoId)}/eventos${qs.toString() ? `?${qs.toString()}` : ""}`;
    source = new EventSource(url);

    source.addEventListener("status", (ev) => {
      if (encerrado) return;
      try {
        onStatus?.({ ...JSON.parse(ev.data), origem: "sse" });
      } catch {
        onStatus?.({ pedido_id: pedidoId, status: "ENFILEIRADO", origem: "sse" });
      }
    });

    source.addEventListener("pedido", (ev) => {
      if (encerrado) return;
      fechar();
      try {
        onTerminal?.({ ...JSON.parse(ev.data), origem: "sse" });
      } catch {
        onTerminal?.({ pedido_id: pedidoId, status: "CONFIRMADO", origem: "sse" });
      }
    });

    source.addEventListener("timeout", () => {
      if (encerrado) return;
      if (source) {
        source.close();
        source = null;
      }
      iniciarPollingFallback(0);
    });

    source.onerror = () => {
      if (encerrado) return;
      if (source) {
        source.close();
        source = null;
      }
      iniciarPollingFallback(0);
    };

    return fechar;
  },
  lojaListarBarracas: () => request("GET", "/auth/loja/barracas"),
  lojaCriarBarraca: (payload) => request("POST", "/auth/loja/barracas", payload),
  lojaAtualizarBarraca: (barracaId, payload) =>
    request("PATCH", `/auth/loja/barracas/${encodeURIComponent(barracaId)}`, payload),
  adminListarLojas: () => request("GET", "/auth/admin/lojas"),
  adminCriarLoja: (payload) => request("POST", "/auth/admin/lojas", payload),
  adminAtualizarLoja: (lojaId, payload) =>
    request("PATCH", `/auth/admin/lojas/${encodeURIComponent(lojaId)}`, payload),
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
