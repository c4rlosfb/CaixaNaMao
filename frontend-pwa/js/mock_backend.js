/* Simulador opcional local (Modo Demo) para testes offline/multi-aba antes do backend da Sprint 4.
 * Desligado por padrao: ativado apenas quando o usuario marca "Modo Demo Local" na tela de login.
 */

import { gerarUUID } from "./db.js";

const STORAGE_KEY = "caixanamao_demo_backend_v1";

function criarEstadoInicial() {
  const b1 = "aaaaaaaa-1111-1111-1111-111111111111";
  const b2 = "bbbbbbbb-2222-2222-2222-222222222222";
  return {
    barracas: [
      { id: b1, nome: "Barraca 01 - Carlos & Edu", login: "barraca01", senha: "123456", ativa: true },
      { id: b2, nome: "Barraca 02 - Luan", login: "barraca02", senha: "123456", ativa: true },
    ],
    usuarios: [
      { id: "00000000-0000-0000-0000-000000000001", login: "admin", senha: "admin123", role: "ADMIN", barraca_id: null, nome: "Administrador Mestre" },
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
  };
}

function lerEstado() {
  const bruto = localStorage.getItem(STORAGE_KEY);
  if (!bruto) {
    const inicial = criarEstadoInicial();
    localStorage.setItem(STORAGE_KEY, JSON.stringify(inicial));
    return inicial;
  }
  return JSON.parse(bruto);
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

  if (method === "POST" && path === "/auth/login") {
    const { login, senha } = body || {};
    const admin = estado.usuarios.find((u) => u.login === login && u.senha === senha);
    if (admin) {
      const access = emitirTokenFake({ sub: admin.id, role: "ADMIN", barraca_id: null, nome: admin.nome, login: admin.login });
      return {
        status: 200,
        correlationId: cid,
        data: { access_token: access, refresh_token: access, role: "ADMIN", barraca_id: null, nome_barraca: admin.nome },
      };
    }
    const barraca = estado.barracas.find((b) => b.login === login && b.senha === senha);
    if (!barraca) throw { status: 401, message: "Login ou senha invalidos (Demo)." };
    if (!barraca.ativa) throw { status: 403, message: "Barraca desativada pelo ADMIN." };

    const access = emitirTokenFake({ sub: barraca.id, role: "BARRACA", barraca_id: barraca.id, nome: barraca.nome, login: barraca.login });
    return {
      status: 200,
      correlationId: cid,
      data: { access_token: access, refresh_token: access, role: "BARRACA", barraca_id: barraca.id, nome_barraca: barraca.nome },
    };
  }

  const user = decodificarTokenFake(token);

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

  if (method === "GET" && path === "/produtos") {
    const itens = estado.itens.filter((i) => i.barraca_id === user.barraca_id);
    return { status: 200, correlationId: cid, data: itens };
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
    const { terminal_id } = body;
    for (const cota of estado.cotas.filter((c) => c.barraca_id === user.barraca_id && c.terminal_id === terminal_id)) {
      if (cota.quantidade_alocada > 0) {
        const itemDb = estado.itens.find((i) => i.id === cota.item_id && i.barraca_id === user.barraca_id);
        if (itemDb) {
          itemDb.quantidade_disponivel += cota.quantidade_alocada;
          itemDb.quantidade_reservada = Math.max(0, itemDb.quantidade_reservada - cota.quantidade_alocada);
        }
        cota.quantidade_alocada = 0;
      }
    }
    salvarEstado(estado);
    return { status: 200, correlationId: cid, data: { sucesso: true, status: "CONFIRMADO", cotas: [] } };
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
      for (const it of venda.itens || []) {
        const cota = estado.cotas.find(
          (c) => c.barraca_id === user.barraca_id && c.terminal_id === terminal_id && c.item_id === it.item_id
        );
        cota.quantidade_alocada -= it.quantidade;
        const itemDb = estado.itens.find((i) => i.id === it.item_id && i.barraca_id === user.barraca_id);
        if (itemDb) {
          itemDb.quantidade_reservada = Math.max(0, itemDb.quantidade_reservada - it.quantidade);
        }
      }
      estado.pedidos.push({ pedido_id: venda.pedido_id, barraca_id: user.barraca_id, terminal_id, criado_em_offline: venda.criado_em_offline });
      resultados.push({ pedido_id: venda.pedido_id, status: "SINCRONIZADO" });
    }
    salvarEstado(estado);
    const cotas = estado.cotas.filter((c) => c.barraca_id === user.barraca_id && c.terminal_id === terminal_id);
    return { status: 200, correlationId: cid, data: { resultados, cotas } };
  }

  // Rotas ADMIN
  if (user.role !== "ADMIN") {
    throw { status: 403, message: "Acesso restrito ao perfil ADMIN." };
  }

  if (method === "GET" && path === "/auth/admin/barracas") {
    return { status: 200, correlationId: cid, data: estado.barracas.map(({ senha, ...rest }) => rest) };
  }

  if (method === "POST" && path === "/auth/admin/barracas") {
    const { nome, login, senha } = body;
    if (estado.barracas.some((b) => b.login === login)) {
      throw { status: 409, message: "Login ja cadastrado." };
    }
    const id = gerarUUID();
    estado.barracas.push({ id, nome, login, senha, ativa: true });
    estado.itens.push(
      { id: gerarUUID(), barraca_id: id, nome: "Coxinha", descricao: "Salgado padrao", preco: 5.5, quantidade_disponivel: 25, quantidade_reservada: 0 },
      { id: gerarUUID(), barraca_id: id, nome: "Agua mineral", descricao: "Garrafa 500ml", preco: 3.0, quantidade_disponivel: 20, quantidade_reservada: 0 }
    );
    salvarEstado(estado);
    return { status: 201, correlationId: cid, data: { id, nome, login, ativa: true } };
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
    for (const cota of estado.cotas.filter((c) => c.barraca_id === bid && c.terminal_id === tid)) {
      if (cota.quantidade_alocada > 0) {
        const itemDb = estado.itens.find((i) => i.id === cota.item_id && i.barraca_id === bid);
        if (itemDb) {
          itemDb.quantidade_disponivel += cota.quantidade_alocada;
          itemDb.quantidade_reservada = Math.max(0, itemDb.quantidade_reservada - cota.quantidade_alocada);
        }
        cota.quantidade_alocada = 0;
      }
    }
    salvarEstado(estado);
    return { status: 200, correlationId: cid, data: { status: "ok", mensagem: "Cotas revogadas e devolvidas." } };
  }

  throw { status: 404, message: `Rota demo nao encontrada: ${method} ${path}` };
}
