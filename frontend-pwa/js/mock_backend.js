/* Simulador opcional local (Modo Demo) para testes offline/multi-aba antes do backend da Sprint 4.
 * Desligado por padrao: ativado apenas quando o usuario marca "Modo Demo Local" na tela de login.
 */

import { gerarUUID } from "./db.js";

const STORAGE_KEY = "caixanamao_demo_backend_v1";

function criarEstadoInicial() {
  const l1 = "cccccccc-3333-3333-3333-333333333333";
  const b1 = "aaaaaaaa-1111-1111-1111-111111111111";
  const b2 = "bbbbbbbb-2222-2222-2222-222222222222";
  return {
    lojas: [
      { id: l1, nome: "CaixaNaMão Demo", slug: "caixanamao-demo", ativa: true },
    ],
    barracas: [
      { id: b1, loja_id: l1, nome: "Barraca 01 - Carlos & Edu", login: "barraca01", senha: "123456", ativa: true },
      { id: b2, loja_id: l1, nome: "Barraca 02 - Luan", login: "barraca02", senha: "123456", ativa: true },
    ],
    usuarios: [
      { id: "00000000-0000-0000-0000-000000000001", login: "admin", senha: "admin123", role: "ADMIN", barraca_id: null, loja_id: null, nome: "Administrador Mestre" },
      { id: "00000000-0000-0000-0000-000000000002", login: "loja", senha: "loja123", role: "LOJA", barraca_id: null, loja_id: l1, nome: "Gestor Loja Demo" },
    ],
    itens: [
      { id: "11111111-1111-1111-1111-111111111111", barraca_id: b1, nome: "Coxinha", descricao: "Salgado de frango assado", preco: 5.5, quantidade_disponivel: 20, quantidade_reservada: 0 },
      { id: "22222222-2222-2222-2222-222222222222", barraca_id: b1, nome: "Pastel de carne", descricao: "Pastel frito na hora", preco: 7.0, quantidade_disponivel: 15, quantidade_reservada: 0 },
      { id: "33333333-3333-3333-3333-333333333333", barraca_id: b1, nome: "Refrigerante lata", descricao: "Lata 350ml gelada", preco: 6.0, quantidade_disponivel: 30, quantidade_reservada: 0 },
      { id: "44444444-4444-4444-4444-444444444444", barraca_id: b1, nome: "Agua mineral", descricao: "Garrafa 500ml", preco: 3.0, quantidade_disponivel: 10, quantidade_reservada: 0 },
      { id: "55555555-5555-5555-5555-555555555555", barraca_id: b2, nome: "Cachorro quente", descricao: "Completo na chapa", preco: 10.0, quantidade_disponivel: 18, quantidade_reservada: 0 },
      { id: "66666666-6666-6666-6666-666666666666", barraca_id: b2, nome: "Suco natural", descricao: "Copo 400ml", preco: 6.5, quantidade_disponivel: 12, quantidade_reservada: 0 },
    ],
    cotas: [], // { barraca_id, terminal_id, item_id, quantidade_alocada, expira_em }
    pedidos: [],
    audit_logs: [
      {
        id: gerarUUID(),
        criado_em: new Date(Date.now() - 180000).toISOString(),
        actor_nome: "Luan Dias (Demo)",
        actor_email: "luan.demo@caixanamao.local",
        oauth_provider: "google",
        auth_method: "oauth2",
        role: "BARRACA",
        barraca_id: b1,
        terminal_id: "demo-terminal-01",
        servico_origem: "servico-autenticacao",
        acao: "LOGIN_OAUTH",
        recurso_tipo: "oauth_callback",
        recurso_id: "google",
        sucesso: true,
        correlation_id: gerarUUID(),
      },
      {
        id: gerarUUID(),
        criado_em: new Date(Date.now() - 120000).toISOString(),
        actor_nome: "Administrador Mestre",
        actor_email: "admin@caixanamao.local",
        oauth_provider: "github",
        auth_method: "oauth2",
        role: "ADMIN",
        barraca_id: null,
        terminal_id: null,
        servico_origem: "servico-autenticacao",
        acao: "LOGIN_OAUTH",
        recurso_tipo: "oauth_callback",
        recurso_id: "github",
        sucesso: true,
        correlation_id: gerarUUID(),
      },
    ],
  };
}

function registrarAuditDemo(estado, entry) {
  if (!Array.isArray(estado.audit_logs)) estado.audit_logs = [];
  estado.audit_logs.unshift({
    id: gerarUUID(),
    criado_em: new Date().toISOString(),
    sucesso: true,
    ...entry,
  });
}

function lerEstado() {
  const bruto = localStorage.getItem(STORAGE_KEY);
  if (!bruto) {
    const inicial = criarEstadoInicial();
    localStorage.setItem(STORAGE_KEY, JSON.stringify(inicial));
    return inicial;
  }
  const estado = JSON.parse(bruto);
  const lojaPadraoId = "cccccccc-3333-3333-3333-333333333333";
  if (!Array.isArray(estado.lojas)) {
    estado.lojas = [{ id: lojaPadraoId, nome: "CaixaNaMão Demo", slug: "caixanamao-demo", ativa: true }];
  }
  for (const b of estado.barracas || []) {
    if (!b.loja_id) b.loja_id = lojaPadraoId;
  }
  if (!estado.usuarios?.some((u) => u.role === "LOJA")) {
    estado.usuarios = estado.usuarios || [];
    estado.usuarios.push({
      id: "00000000-0000-0000-0000-000000000002",
      login: "loja",
      senha: "loja123",
      role: "LOJA",
      barraca_id: null,
      loja_id: lojaPadraoId,
      nome: "Gestor Loja Demo",
    });
  }
  return estado;
}

function salvarEstado(estado) {
  localStorage.setItem(STORAGE_KEY, JSON.stringify(estado));
}

function emitirTokenFake(payload) {
  const b64 = btoa(unescape(encodeURIComponent(JSON.stringify(payload))));
  return `demo.${b64}.sig`;
}

function decodificarTokenFake(token) {
  if (!token || !token.startsWith("demo.")) {
    throw { status: 401, message: "Token invalido no modo demo." };
  }
  const parte = token.split(".")[1];
  return JSON.parse(decodeURIComponent(escape(atob(parte))));
}

export async function mockRequest({ method, path, body, token, correlationId }) {
  const estado = lerEstado();
  const cid = correlationId || gerarUUID();

  if (method === "GET" && path === "/health") {
    return { status: 200, correlationId: cid, data: { status: "ok", mode: "demo-local" } };
  }

  // OAuth 2.0 (PKCE) simulado no Modo Demo Local
  const matchOAuthLogin = path.match(/^\/auth\/oauth\/([^/?]+)\/login(?:\?(.*))?$/);
  if (method === "GET" && matchOAuthLogin) {
    const provider = decodeURIComponent(matchOAuthLogin[1]).toLowerCase();
    const qs = new URLSearchParams(matchOAuthLogin[2] || "");
    const redirectUri = qs.get("redirect_uri") || `${window.location.origin}${window.location.pathname}`;
    const state = `demo-state-${gerarUUID().slice(0, 8)}`;
    const code = `demo-code-${provider}-${gerarUUID().slice(0, 8)}`;
    const sep = redirectUri.includes("?") ? "&" : "?";
    return {
      status: 200,
      correlationId: cid,
      data: {
        provider,
        state,
        authorization_url: `${redirectUri}${sep}code=${encodeURIComponent(code)}&state=${encodeURIComponent(state)}`,
      },
    };
  }

  const matchOAuthCallback = path.match(/^\/auth\/oauth\/([^/?]+)\/callback$/);
  if (method === "POST" && matchOAuthCallback) {
    const provider = decodeURIComponent(matchOAuthCallback[1]).toLowerCase();
    const { code, state, code_verifier: codeVerifier } = body || {};
    if (!code || !state || !codeVerifier) {
      throw { status: 400, message: "Parametros OAuth PKCE incompletos (code, state, code_verifier)." };
    }
    const isAdmin = provider === "github";
    const barracaDemo = estado.barracas[0];
    let lojaDemo = null;
    if (!isAdmin) {
      if (!barracaDemo || !barracaDemo.ativa) {
        throw { status: 403, message: "Barraca desativada pelo ADMIN." };
      }
      lojaDemo = (estado.lojas || []).find((l) => String(l.id) === String(barracaDemo.loja_id)) || null;
      if (lojaDemo && !lojaDemo.ativa) {
        throw { status: 403, message: "Loja desativada pelo ADMIN." };
      }
    }
    const actorNome = isAdmin ? "Admin OAuth (GitHub Demo)" : "Operador OAuth (Google Demo)";
    const actorEmail = isAdmin ? "admin.oauth@github.demo" : "operador.oauth@gmail.demo";
    const payload = {
      sub: isAdmin ? "00000000-0000-0000-0000-000000000001" : barracaDemo.id,
      role: isAdmin ? "ADMIN" : "BARRACA",
      barraca_id: isAdmin ? null : barracaDemo.id,
      loja_id: isAdmin ? null : (barracaDemo.loja_id || null),
      sessao_versao: isAdmin ? 0 : Number(lojaDemo?.sessao_versao || 0),
      nome: actorNome,
      email: actorEmail,
      oauth_provider: provider,
      auth_method: "oauth2",
      login: actorEmail,
    };
    const access = emitirTokenFake(payload);
    registrarAuditDemo(estado, {
      actor_nome: actorNome,
      actor_email: actorEmail,
      oauth_provider: provider,
      auth_method: "oauth2",
      role: payload.role,
      barraca_id: payload.barraca_id,
      loja_id: payload.loja_id,
      terminal_id: null,
      servico_origem: "servico-autenticacao",
      acao: "LOGIN_OAUTH",
      recurso_tipo: "oauth_callback",
      recurso_id: provider,
      sucesso: true,
      correlation_id: cid,
    });
    salvarEstado(estado);
    return {
      status: 200,
      correlationId: cid,
      data: {
        access_token: access,
        refresh_token: access,
        role: payload.role,
        barraca_id: payload.barraca_id,
        loja_id: payload.loja_id,
        nome_barraca: isAdmin ? "Login Mestre (ADMIN)" : barracaDemo.nome,
        actor_nome: actorNome,
        actor_email: actorEmail,
        oauth_provider: provider,
        auth_method: "oauth2",
      },
    };
  }

  if (method === "POST" && path === "/auth/login") {
    const { login, senha } = body || {};
    const usuario = estado.usuarios.find((u) => u.login === login && u.senha === senha);
    if (usuario) {
      const lojaObj = usuario.loja_id ? (estado.lojas || []).find((l) => l.id === usuario.loja_id) : null;
      if (usuario.role === "LOJA" && lojaObj && !lojaObj.ativa) {
        throw { status: 403, message: "Acesso da loja desativado (Demo)." };
      }
      const access = emitirTokenFake({
        sub: usuario.id,
        role: usuario.role,
        barraca_id: null,
        loja_id: usuario.loja_id || null,
        sessao_versao: Number(lojaObj?.sessao_versao || 0),
        nome: usuario.nome,
        login: usuario.login,
      });
      return {
        status: 200,
        correlationId: cid,
        data: {
          access_token: access,
          refresh_token: access,
          role: usuario.role,
          barraca_id: null,
          loja_id: usuario.loja_id || null,
          nome_loja: lojaObj ? lojaObj.nome : null,
          nome_barraca: usuario.role === "ADMIN" ? usuario.nome : null,
        },
      };
    }
    const barraca = estado.barracas.find((b) => b.login === login && b.senha === senha);
    if (!barraca) throw { status: 401, message: "Login ou senha invalidos (Demo)." };
    if (!barraca.ativa) throw { status: 403, message: "Barraca desativada pelo ADMIN." };
    const lojaBarraca = (estado.lojas || []).find((l) => String(l.id) === String(barraca.loja_id));
    if (lojaBarraca && !lojaBarraca.ativa) {
      throw { status: 403, message: "Loja desativada pelo ADMIN." };
    }

    const access = emitirTokenFake({
      sub: barraca.id,
      role: "BARRACA",
      barraca_id: barraca.id,
      loja_id: barraca.loja_id || null,
      sessao_versao: Number(lojaBarraca?.sessao_versao || 0),
      nome: barraca.nome,
      login: barraca.login,
    });
    return {
      status: 200,
      correlationId: cid,
      data: { access_token: access, refresh_token: access, role: "BARRACA", barraca_id: barraca.id, loja_id: barraca.loja_id || null, nome_barraca: barraca.nome },
    };
  }

  if (method === "POST" && path === "/auth/refresh") {
    const refreshToken = body?.refresh_token;
    if (!refreshToken) {
      throw { status: 401, message: "Refresh token ausente (Demo)." };
    }
    const payload = decodificarTokenFake(refreshToken);
    validarSessaoAtivaDemo(estado, payload);
    const novoAccess = emitirTokenFake({ ...payload, refreshed_at: Date.now() });
    return {
      status: 200,
      correlationId: cid,
      data: {
        access_token: novoAccess,
        refresh_token: refreshToken,
        token_type: "bearer",
      },
    };
  }

  const user = decodificarTokenFake(token);
  validarSessaoAtivaDemo(estado, user);

  // Consulta de Trilha de Auditoria com RBAC (Issue #62 / #64)
  if (method === "GET" && path.startsWith("/audit/acoes")) {
    const queryStr = path.includes("?") ? path.split("?")[1] : "";
    const params = new URLSearchParams(queryStr);
    const filtroEmail = (params.get("actor_email") || "").toLowerCase();
    const filtroAcao = (params.get("acao") || "").toUpperCase();
    const filtroCid = (params.get("correlation_id") || "").toLowerCase();
    const limit = Math.min(200, Math.max(1, Number(params.get("limit") || 50)));

    let itens = Array.isArray(estado.audit_logs) ? [...estado.audit_logs] : [];
    // RBAC rigoroso: BARRACA ve propria barraca; LOJA ve propria loja e suas barracas; ADMIN ve tudo
    if (user.role === "BARRACA") {
      itens = itens.filter((a) => String(a.barraca_id) === String(user.barraca_id));
    } else if (user.role === "LOJA") {
      const idsBarracasLoja = new Set(
        (estado.barracas || [])
          .filter((b) => String(b.loja_id) === String(user.loja_id))
          .map((b) => String(b.id))
      );
      itens = itens.filter(
        (a) =>
          String(a.loja_id || "") === String(user.loja_id) ||
          (a.barraca_id && idsBarracasLoja.has(String(a.barraca_id)))
      );
    }
    if (filtroEmail) {
      itens = itens.filter(
        (a) =>
          String(a.actor_email || "").toLowerCase().includes(filtroEmail) ||
          String(a.actor_nome || "").toLowerCase().includes(filtroEmail)
      );
    }
    if (filtroAcao) {
      itens = itens.filter((a) => String(a.acao || "").toUpperCase() === filtroAcao);
    }
    if (filtroCid) {
      itens = itens.filter((a) => String(a.correlation_id || "").toLowerCase().includes(filtroCid));
    }

    return {
      status: 200,
      correlationId: cid,
      data: { total: itens.length, itens: itens.slice(0, limit) },
    };
  }

  if (method === "GET" && path === "/auth/me") {
    const barraca = user.barraca_id ? estado.barracas.find((b) => b.id === user.barraca_id) : null;
    return {
      status: 200,
      correlationId: cid,
      data: {
        id: user.sub,
        nome: user.nome,
        login: user.login,
        role: user.role,
        ativo: true,
        barraca_id: user.barraca_id || null,
        barraca_nome: barraca ? barraca.nome : null,
        barraca_ativa: barraca ? barraca.ativa : null,
      },
    };
  }

  if (method === "GET" && (path === "/produtos" || path.startsWith("/produtos?"))) {
    const queryStr = path.includes("?") ? path.split("?")[1] : "";
    const params = new URLSearchParams(queryStr);
    const barracaFiltro = params.get("barraca_id");
    if (user.role === "ADMIN") {
      const itens = barracaFiltro
        ? estado.itens.filter((i) => String(i.barraca_id) === String(barracaFiltro))
        : estado.itens;
      return { status: 200, correlationId: cid, data: itens };
    }
    if (user.role === "LOJA") {
      const barracasLoja = new Set(
        estado.barracas.filter((b) => String(b.loja_id) === String(user.loja_id)).map((b) => String(b.id))
      );
      if (barracaFiltro) {
        if (!barracasLoja.has(String(barracaFiltro))) {
          throw { status: 403, message: "Barraca não pertence à sua loja." };
        }
        return {
          status: 200,
          correlationId: cid,
          data: estado.itens.filter((i) => String(i.barraca_id) === String(barracaFiltro)),
        };
      }
      return {
        status: 200,
        correlationId: cid,
        data: estado.itens.filter((i) => barracasLoja.has(String(i.barraca_id))),
      };
    }
    const itens = estado.itens.filter((i) => i.barraca_id === user.barraca_id);
    return { status: 200, correlationId: cid, data: itens };
  }

  if (method === "GET" && (path === "/pedidos" || path.startsWith("/pedidos?"))) {
    const queryStr = path.includes("?") ? path.split("?")[1] : "";
    const params = new URLSearchParams(queryStr);
    const barracaFiltro = params.get("barraca_id");
    const limit = Math.min(100, Math.max(1, Number(params.get("limit") || 20)));
    const offset = Math.max(0, Number(params.get("offset") || 0));
    let filtrados = [];
    if (user.role === "LOJA") {
      if (barracaFiltro) {
        const barracasLoja = new Set(
          estado.barracas.filter((b) => String(b.loja_id) === String(user.loja_id)).map((b) => String(b.id))
        );
        if (!barracasLoja.has(String(barracaFiltro))) {
          throw { status: 403, message: "Barraca não pertence à sua loja." };
        }
        filtrados = estado.pedidos.filter((p) => String(p.barraca_id) === String(barracaFiltro));
      } else {
        filtrados = [];
      }
    } else if (user.role === "ADMIN") {
      filtrados = barracaFiltro
        ? estado.pedidos.filter((p) => String(p.barraca_id) === String(barracaFiltro))
        : estado.pedidos;
    } else {
      filtrados = estado.pedidos.filter((p) => String(p.barraca_id) === String(user.barraca_id));
    }
    const ordenados = [...filtrados].sort((a, b) => String(b.criado_em || "").localeCompare(String(a.criado_em || "")));
    const slice = ordenados.slice(offset, offset + limit).map((p) => ({
      ...p,
      id: p.id || p.pedido_id,
      status: p.status || "CONFIRMADO",
    }));
    return { status: 200, correlationId: cid, data: { total: filtrados.length, items: slice } };
  }

  const matchCotas = path.match(/^\/estoque\/cotas\/([^/]+)$/);
  if (method === "GET" && matchCotas) {
    const terminalId = matchCotas[1];
    const cotas = estado.cotas.filter((c) => c.barraca_id === user.barraca_id && c.terminal_id === terminalId);
    return { status: 200, correlationId: cid, data: { cotas } };
  }

  if (method === "POST" && path === "/estoque/cotas/alocar") {
    const { terminal_id, itens } = body;
    const expira = new Date(Date.now() + 8 * 3600 * 1000).toISOString();
    for (const reqItem of itens || []) {
      const itemDb = estado.itens.find((i) => i.id === reqItem.item_id && i.barraca_id === user.barraca_id);
      if (!itemDb || itemDb.quantidade_disponivel < reqItem.quantidade) {
        throw { status: 422, message: `Estoque central insuficiente para ${itemDb ? itemDb.nome : reqItem.item_id}.` };
      }
    }
    for (const reqItem of itens || []) {
      const itemDb = estado.itens.find((i) => i.id === reqItem.item_id && i.barraca_id === user.barraca_id);
      itemDb.quantidade_disponivel -= reqItem.quantidade;
      itemDb.quantidade_reservada += reqItem.quantidade;
      let cota = estado.cotas.find(
        (c) => c.barraca_id === user.barraca_id && c.terminal_id === terminal_id && c.item_id === reqItem.item_id
      );
      if (!cota) {
        cota = { barraca_id: user.barraca_id, terminal_id, item_id: reqItem.item_id, quantidade_alocada: 0, expira_em: expira };
        estado.cotas.push(cota);
      }
      cota.quantidade_alocada += reqItem.quantidade;
      cota.expira_em = expira;
    }
    salvarEstado(estado);
    const cotas = estado.cotas.filter((c) => c.barraca_id === user.barraca_id && c.terminal_id === terminal_id);
    return { status: 200, correlationId: cid, data: { sucesso: true, status: "CONFIRMADO", cotas } };
  }

  if (method === "POST" && path === "/estoque/cotas/devolver") {
    const { terminal_id, itens = [] } = body || {};
    const cotasRestantes = aplicarDevolucaoCotaDemo(estado, user.barraca_id, terminal_id, itens);
    salvarEstado(estado);
    return { status: 200, correlationId: cid, data: { sucesso: true, status: "CONFIRMADO", cotas: cotasRestantes } };
  }

  if (method === "POST" && path === "/pedidos/sincronizar-offline") {
    const { terminal_id, vendas } = body;
    const resultados = [];
    for (const venda of vendas || []) {
      const ja = estado.pedidos.find((p) => p.pedido_id === venda.pedido_id);
      if (ja) {
        resultados.push({ pedido_id: venda.pedido_id, status: "SINCRONIZADO_ANTERIORMENTE" });
        continue;
      }
      let ok = true;
      for (const it of venda.itens || []) {
        const cota = estado.cotas.find(
          (c) => c.barraca_id === user.barraca_id && c.terminal_id === terminal_id && c.item_id === it.item_id
        );
        if (!cota || cota.quantidade_alocada < it.quantidade) {
          ok = false;
          break;
        }
      }
      if (!ok) {
        resultados.push({ pedido_id: venda.pedido_id, status: "ERRO_COTA_INSUFICIENTE", mensagem: "Cota insuficiente no servidor." });
        continue;
      }
      let totalVenda = 0;
      const itensGravados = [];
      for (const it of venda.itens || []) {
        const cota = estado.cotas.find(
          (c) => c.barraca_id === user.barraca_id && c.terminal_id === terminal_id && c.item_id === it.item_id
        );
        cota.quantidade_alocada -= it.quantidade;
        const itemDb = estado.itens.find((i) => i.id === it.item_id && i.barraca_id === user.barraca_id);
        const precoUnit = Number(it.preco_unitario ?? itemDb?.preco ?? 0);
        const qtd = Number(it.quantidade || 0);
        const sub = precoUnit * qtd;
        totalVenda += sub;
        itensGravados.push({
          item_id: it.item_id,
          quantidade: qtd,
          preco_unitario: precoUnit.toFixed(2),
          subtotal: sub.toFixed(2),
        });
        if (itemDb) {
          itemDb.quantidade_reservada = Math.max(0, itemDb.quantidade_reservada - qtd);
        }
      }
      estado.pedidos.push({
        id: venda.pedido_id,
        pedido_id: venda.pedido_id,
        barraca_id: user.barraca_id,
        terminal_id,
        status: "CONFIRMADO",
        total: totalVenda.toFixed(2),
        itens: itensGravados,
        criado_em: venda.criado_em_offline || new Date().toISOString(),
        criado_em_offline: venda.criado_em_offline,
      });
      resultados.push({ pedido_id: venda.pedido_id, status: "SINCRONIZADO" });
    }
    registrarAuditDemo(estado, {
      actor_nome: user.nome || user.login,
      actor_email: user.email || user.login,
      oauth_provider: user.oauth_provider || null,
      auth_method: user.auth_method || "password",
      role: user.role,
      barraca_id: user.barraca_id,
      terminal_id,
      servico_origem: "servico-pedidos",
      acao: "SYNC_OFFLINE",
      recurso_tipo: "lote_offline",
      recurso_id: `${resultados.length}_vendas`,
      sucesso: true,
      correlation_id: cid,
    });
    salvarEstado(estado);
    const cotas = estado.cotas.filter((c) => c.barraca_id === user.barraca_id && c.terminal_id === terminal_id);
    return { status: 200, correlationId: cid, data: { resultados, cotas } };
  }

  // Pedido assíncrono (202 Accepted — Issue #95 / #97)
  if (method === "POST" && path === "/pedidos/async") {
    if (user.role !== "BARRACA") {
      throw { status: 403, message: "Apenas operadores BARRACA podem enfileirar pedidos." };
    }
    const itensReq = Array.isArray(body?.itens) ? body.itens : [];
    if (!itensReq.length) throw { status: 422, message: "Informe ao menos 1 item." };

    let total = 0;
    for (const it of itensReq) {
      const prod = estado.itens.find((p) => p.id === it.item_id && p.barraca_id === user.barraca_id);
      if (!prod) throw { status: 422, message: "Item não pertence à barraca." };
      if (prod.quantidade_disponivel < Number(it.quantidade)) {
        throw { status: 409, message: `Estoque central insuficiente para ${prod.nome}.` };
      }
      total += Number(prod.preco) * Number(it.quantidade);
    }
    for (const it of itensReq) {
      const prod = estado.itens.find((p) => p.id === it.item_id && p.barraca_id === user.barraca_id);
      prod.quantidade_disponivel -= Number(it.quantidade);
    }
    const pedidoId = gerarUUID();
    estado.pedidos.push({
      pedido_id: pedidoId,
      id: pedidoId,
      barraca_id: user.barraca_id,
      status: "CONFIRMADO",
      total: total.toFixed(2),
      itens: itensReq,
      criado_em: new Date().toISOString(),
    });
    registrarAuditDemo(estado, {
      actor_nome: user.nome || user.login || "Operador",
      actor_email: user.email || `${user.login || "operador"}@caixanamao.local`,
      oauth_provider: user.oauth_provider || "local",
      auth_method: user.auth_method || "password",
      role: user.role,
      barraca_id: user.barraca_id,
      loja_id: user.loja_id || null,
      terminal_id: null,
      servico_origem: "servico-pedidos",
      acao: "PEDIDO_CRIADO",
      recurso_tipo: "pedido",
      recurso_id: pedidoId,
      sucesso: true,
      correlation_id: cid,
    });
    salvarEstado(estado);
    return {
      status: 202,
      correlationId: cid,
      data: {
        pedido_id: pedidoId,
        status: "ENFILEIRADO",
        status_url: `/pedidos/${pedidoId}`,
        eventos_url: `/pedidos/${pedidoId}/eventos`,
        correlation_id: cid,
      },
    };
  }

  const matchPedidoGet = path.match(/^\/pedidos\/([^/]+)$/);
  if (method === "GET" && matchPedidoGet) {
    const pid = matchPedidoGet[1];
    const pedido = estado.pedidos.find((p) => p.pedido_id === pid || p.id === pid);
    if (!pedido) throw { status: 404, message: "Pedido ainda não persistido." };
    if (user.role === "BARRACA" && String(pedido.barraca_id) !== String(user.barraca_id)) {
      throw { status: 404, message: "Pedido não encontrado." };
    }
    return { status: 200, correlationId: cid, data: { ...pedido, id: pedido.id || pedido.pedido_id, status: pedido.status || "CONFIRMADO" } };
  }

  // Rotas LOJA (Hierarquia 3 níveis — Issue #90 / #97)
  if (path.startsWith("/auth/loja/")) {
    if (user.role !== "LOJA") {
      throw { status: 403, message: "Acesso restrito ao perfil LOJA." };
    }
    if (method === "GET" && path === "/auth/loja/barracas") {
      const lista = estado.barracas
        .filter((b) => String(b.loja_id) === String(user.loja_id))
        .map(({ senha, ...rest }) => rest);
      return { status: 200, correlationId: cid, data: lista };
    }
    if (method === "POST" && path === "/auth/loja/barracas") {
      const { nome, login, senha } = body || {};
      if (estado.barracas.some((b) => b.login === login)) {
        throw { status: 409, message: "Login ja cadastrado." };
      }
      const id = gerarUUID();
      const nova = { id, loja_id: user.loja_id, nome, login, senha, ativa: true };
      estado.barracas.push(nova);
      estado.itens.push(
        { id: gerarUUID(), barraca_id: id, nome: "Coxinha", descricao: "Salgado padrao", preco: 5.5, quantidade_disponivel: 25, quantidade_reservada: 0 },
        { id: gerarUUID(), barraca_id: id, nome: "Agua mineral", descricao: "Garrafa 500ml", preco: 3.0, quantidade_disponivel: 20, quantidade_reservada: 0 }
      );
      registrarAuditDemo(estado, {
        actor_nome: user.nome || user.login || "Gestor Loja",
        actor_email: `${user.login || "loja"}@caixanamao.local`,
        oauth_provider: "local",
        auth_method: "password",
        role: "LOJA",
        barraca_id: id,
        loja_id: user.loja_id,
        terminal_id: null,
        servico_origem: "servico-autenticacao",
        acao: "BARRACA_CRIADA",
        recurso_tipo: "barraca",
        recurso_id: id,
        sucesso: true,
        correlation_id: cid,
      });
      salvarEstado(estado);
      const { senha: _s, ...pub } = nova;
      return { status: 201, correlationId: cid, data: pub };
    }
    const matchLojaPatch = path.match(/^\/auth\/loja\/barracas\/([^/]+)$/);
    if (method === "PATCH" && matchLojaPatch) {
      const barraca = estado.barracas.find((b) => b.id === matchLojaPatch[1]);
      if (!barraca) throw { status: 404, message: "Barraca não encontrada." };
      if (String(barraca.loja_id) !== String(user.loja_id)) {
        throw { status: 403, message: "Barraca pertence a outra loja." };
      }
      if (body?.nome !== undefined) barraca.nome = body.nome;
      if (body?.ativa !== undefined) barraca.ativa = Boolean(body.ativa);
      registrarAuditDemo(estado, {
        actor_nome: user.nome || user.login || "Gestor Loja",
        actor_email: `${user.login || "loja"}@caixanamao.local`,
        oauth_provider: "local",
        auth_method: "password",
        role: "LOJA",
        barraca_id: barraca.id,
        loja_id: user.loja_id,
        terminal_id: null,
        servico_origem: "servico-autenticacao",
        acao: "BARRACA_ATUALIZADA",
        recurso_tipo: "barraca",
        recurso_id: barraca.id,
        sucesso: true,
        correlation_id: cid,
      });
      salvarEstado(estado);
      const { senha: _s, ...pub } = barraca;
      return { status: 200, correlationId: cid, data: pub };
    }
    throw { status: 404, message: `Rota loja demo nao encontrada: ${method} ${path}` };
  }

  // Rotas ADMIN
  if (user.role !== "ADMIN") {
    throw { status: 403, message: "Acesso restrito ao perfil ADMIN." };
  }

  if (method === "GET" && path === "/auth/admin/lojas") {
    const lista = (estado.lojas || []).map((l) => ({
      ...l,
      total_barracas: estado.barracas.filter((b) => String(b.loja_id) === String(l.id)).length,
    }));
    return { status: 200, correlationId: cid, data: lista };
  }

  if (method === "POST" && path === "/auth/admin/lojas") {
    const nome = String(body?.nome || "").trim();
    const slugRaw = String(body?.slug || "").trim();
    if (nome.length < 3 || nome.length > 120) {
      throw { status: 422, message: "Nome da loja deve ter entre 3 e 120 caracteres." };
    }
    if (slugRaw.length < 3 || slugRaw.length > 80 || !/^[a-z0-9][a-z0-9-]*$/.test(slugRaw)) {
      throw { status: 422, message: "Slug inválido (apenas letras minúsculas, números e hífen; 3 a 80 chars)." };
    }
    const slug = slugRaw;
    if ((estado.lojas || []).some((l) => l.slug === slug)) {
      throw { status: 409, message: "Slug já utilizado por outra loja." };
    }
    const nova = {
      id: gerarUUID(),
      nome,
      slug,
      ativa: body?.ativa !== undefined ? Boolean(body.ativa) : true,
      criado_em: new Date().toISOString(),
    };
    estado.lojas = estado.lojas || [];
    estado.lojas.push(nova);
    registrarAuditDemo(estado, {
      actor_nome: user.nome || user.login || "ADMIN",
      actor_email: `${user.login || "admin"}@caixanamao.local`,
      oauth_provider: "local",
      auth_method: "password",
      role: "ADMIN",
      barraca_id: null,
      loja_id: nova.id,
      terminal_id: null,
      servico_origem: "servico-autenticacao",
      acao: "LOJA_CRIADA",
      recurso_tipo: "loja",
      recurso_id: nova.id,
      sucesso: true,
      correlation_id: cid,
    });
    salvarEstado(estado);
    return { status: 201, correlationId: cid, data: { ...nova, total_barracas: 0 } };
  }

  const matchAdminLojaPatch = path.match(/^\/auth\/admin\/lojas\/([^/]+)$/);
  if (method === "PATCH" && matchAdminLojaPatch) {
    const loja = (estado.lojas || []).find((l) => l.id === matchAdminLojaPatch[1]);
    if (!loja) throw { status: 404, message: "Loja não encontrada." };
    if (body?.nome !== undefined) loja.nome = String(body.nome).trim();
    if (body?.ativa !== undefined) {
      loja.ativa = Boolean(body.ativa);
      if (!loja.ativa) {
        // Incrementa versão da sessão para revogar permanentemente tokens anteriores (não ressuscitam ao reativar)
        loja.sessao_versao = Number(loja.sessao_versao || 0) + 1;
      }
    }
    registrarAuditDemo(estado, {
      actor_nome: user.nome || user.login || "ADMIN",
      actor_email: `${user.login || "admin"}@caixanamao.local`,
      oauth_provider: "local",
      auth_method: "password",
      role: "ADMIN",
      barraca_id: null,
      loja_id: loja.id,
      terminal_id: null,
      servico_origem: "servico-autenticacao",
      acao: "LOJA_ATUALIZADA",
      recurso_tipo: "loja",
      recurso_id: loja.id,
      sucesso: true,
      correlation_id: cid,
    });
    salvarEstado(estado);
    const total_barracas = estado.barracas.filter((b) => String(b.loja_id) === String(loja.id)).length;
    return { status: 200, correlationId: cid, data: { ...loja, total_barracas } };
  }

  if (method === "GET" && path === "/auth/admin/barracas") {
    return { status: 200, correlationId: cid, data: estado.barracas.map(({ senha, ...rest }) => rest) };
  }

  if (method === "POST" && path === "/auth/admin/barracas") {
    const { nome, login, senha, loja_id } = body;
    if (estado.barracas.some((b) => b.login === login)) {
      throw { status: 409, message: "Login ja cadastrado." };
    }
    const lojaAlvoId = loja_id || (estado.lojas?.[0]?.id ?? null);
    if (loja_id && !(estado.lojas || []).some((l) => String(l.id) === String(loja_id))) {
      throw { status: 404, message: "Loja informada não encontrada." };
    }
    const id = gerarUUID();
    estado.barracas.push({ id, loja_id: lojaAlvoId, nome, login, senha, ativa: true });
    estado.itens.push(
      { id: gerarUUID(), barraca_id: id, nome: "Coxinha", descricao: "Salgado padrao", preco: 5.5, quantidade_disponivel: 25, quantidade_reservada: 0 },
      { id: gerarUUID(), barraca_id: id, nome: "Agua mineral", descricao: "Garrafa 500ml", preco: 3.0, quantidade_disponivel: 20, quantidade_reservada: 0 }
    );
    salvarEstado(estado);
    return { status: 201, correlationId: cid, data: { id, loja_id: lojaAlvoId, nome, login, ativa: true } };
  }

  const matchStatus = path.match(/^\/auth\/admin\/barracas\/([^/]+)\/status$/);
  if (method === "PATCH" && matchStatus) {
    const barraca = estado.barracas.find((b) => b.id === matchStatus[1]);
    if (!barraca) throw { status: 404, message: "Barraca nao encontrada." };
    barraca.ativa = Boolean(body.ativa);
    salvarEstado(estado);
    return { status: 200, correlationId: cid, data: { id: barraca.id, ativa: barraca.ativa } };
  }

  const matchReset = path.match(/^\/auth\/admin\/barracas\/([^/]+)\/reset-senha$/);
  if (method === "POST" && matchReset) {
    const barraca = estado.barracas.find((b) => b.id === matchReset[1]);
    if (!barraca) throw { status: 404, message: "Barraca nao encontrada." };
    barraca.senha = body.senha_nova || body.nova_senha;
    salvarEstado(estado);
    return { status: 200, correlationId: cid, data: { status: "ok" } };
  }

  const matchAdminCotas = path.match(/^\/admin\/barracas\/([^/]+)\/cotas$/);
  if (method === "GET" && matchAdminCotas) {
    const bid = matchAdminCotas[1];
    const itensMap = new Map(estado.itens.map((i) => [i.id, i.nome]));
    const cotas = estado.cotas
      .filter((c) => c.barraca_id === bid && c.quantidade_alocada > 0)
      .map((c) => ({ ...c, item_nome: itensMap.get(c.item_id) || c.item_id }));
    return { status: 200, correlationId: cid, data: { cotas } };
  }

  const matchRevogar = path.match(/^\/admin\/barracas\/([^/]+)\/cotas\/([^/]+)\/revogar$/);
  if (method === "POST" && matchRevogar) {
    const [, bid, tid] = matchRevogar;
    const itens = Array.isArray(body?.itens) ? body.itens : [];
    const cotasRestantes = aplicarDevolucaoCotaDemo(estado, bid, tid, itens);
    salvarEstado(estado);
    return {
      status: 200,
      correlationId: cid,
      data: { sucesso: true, status: "CONFIRMADO", mensagem: "Cota revogada e devolvida.", cotas: cotasRestantes },
    };
  }

  throw { status: 404, message: `Rota demo nao encontrada: ${method} ${path}` };
}

function validarSessaoAtivaDemo(estado, payload) {
  if (!payload || payload.role === "ADMIN") return;
  if (payload.role === "BARRACA") {
    const barraca = estado.barracas.find((b) => String(b.id) === String(payload.barraca_id));
    if (!barraca || !barraca.ativa) {
      throw { status: 403, message: "Sessão revogada: barraca desativada." };
    }
    const lojaObj = (estado.lojas || []).find((l) => String(l.id) === String(barraca.loja_id));
    if (lojaObj) {
      if (!lojaObj.ativa) {
        throw { status: 403, message: "Sessão revogada: loja desativada." };
      }
      if (Number(payload.sessao_versao ?? 0) !== Number(lojaObj.sessao_versao ?? 0)) {
        throw { status: 403, message: "Sessão revogada permanentemente após desativação da loja." };
      }
    }
  } else if (payload.role === "LOJA") {
    const lojaObj = (estado.lojas || []).find((l) => String(l.id) === String(payload.loja_id));
    if (lojaObj) {
      if (!lojaObj.ativa) {
        throw { status: 403, message: "Sessão revogada: loja desativada." };
      }
      if (Number(payload.sessao_versao ?? 0) !== Number(lojaObj.sessao_versao ?? 0)) {
        throw { status: 403, message: "Sessão revogada permanentemente após desativação da loja." };
      }
    }
  }
}

function aplicarDevolucaoCotaDemo(estado, barracaId, terminalId, itens) {
  const solicitados = Array.isArray(itens) ? itens : [];
  if (solicitados.length > 0) {
    const vistos = new Set();
    for (const req of solicitados) {
      if (vistos.has(req.item_id)) {
        throw { status: 422, message: "Itens duplicados na devolução de cota não são permitidos." };
      }
      vistos.add(req.item_id);
      const qtd = Number(req.quantidade || 0);
      if (!Number.isInteger(qtd) || qtd <= 0) {
        throw { status: 400, message: "Quantidade de devolução deve ser maior que zero." };
      }
      const cota = estado.cotas.find(
        (c) => c.barraca_id === barracaId && c.terminal_id === terminalId && c.item_id === req.item_id
      );
      if (!cota || cota.quantidade_alocada < qtd) {
        throw { status: 409, message: "Quantidade solicitada excede a cota alocada no terminal." };
      }
    }
    for (const req of solicitados) {
      const qtd = Number(req.quantidade);
      const cota = estado.cotas.find(
        (c) => c.barraca_id === barracaId && c.terminal_id === terminalId && c.item_id === req.item_id
      );
      const itemDb = estado.itens.find((i) => i.id === cota.item_id && i.barraca_id === barracaId);
      if (itemDb) {
        itemDb.quantidade_disponivel += qtd;
        itemDb.quantidade_reservada = Math.max(0, itemDb.quantidade_reservada - qtd);
      }
      cota.quantidade_alocada -= qtd;
    }
  } else {
    for (const cota of estado.cotas.filter((c) => c.barraca_id === barracaId && c.terminal_id === terminalId)) {
      if (cota.quantidade_alocada > 0) {
        const itemDb = estado.itens.find((i) => i.id === cota.item_id && i.barraca_id === barracaId);
        if (itemDb) {
          itemDb.quantidade_disponivel += cota.quantidade_alocada;
          itemDb.quantidade_reservada = Math.max(0, itemDb.quantidade_reservada - cota.quantidade_alocada);
        }
        cota.quantidade_alocada = 0;
      }
    }
  }
  return estado.cotas.filter(
    (c) => c.barraca_id === barracaId && c.terminal_id === terminalId && c.quantidade_alocada > 0
  );
}
