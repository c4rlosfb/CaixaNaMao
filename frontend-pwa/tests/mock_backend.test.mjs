import test from "node:test";
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { fileURLToPath } from "node:url";

const __dirname = path.dirname(fileURLToPath(import.meta.url));

// Polyfill mínimo de localStorage para executar mock_backend.js no Node.js
const store = new Map();
globalThis.localStorage = {
  getItem: (k) => (store.has(k) ? store.get(k) : null),
  setItem: (k, v) => store.set(k, String(v)),
  removeItem: (k) => store.delete(k),
  clear: () => store.clear(),
};

const { mockRequest } = await import("../js/mock_backend.js");

test.beforeEach(() => {
  store.clear();
});

async function loginDemo(login, senha) {
  const resp = await mockRequest({
    method: "POST",
    path: "/auth/login",
    body: { login, senha },
  });
  assert.equal(resp.status, 200);
  return resp.data;
}

test("Perfil LOJA: lista, cria, alterna status de barracas e consulta auditoria da própria loja", async () => {
  const authLoja = await loginDemo("loja", "loja123");
  assert.equal(authLoja.role, "LOJA");
  assert.ok(authLoja.loja_id);

  const listInicial = await mockRequest({
    method: "GET",
    path: "/auth/loja/barracas",
    token: authLoja.access_token,
  });
  assert.equal(listInicial.status, 200);
  assert.equal(listInicial.data.length, 2);

  const criada = await mockRequest({
    method: "POST",
    path: "/auth/loja/barracas",
    token: authLoja.access_token,
    body: { nome: "Barraca 03 - Teste", login: "barraca03", senha: "senha1234" },
  });
  assert.equal(criada.status, 201);
  assert.equal(criada.data.ativa, true);

  const inativada = await mockRequest({
    method: "PATCH",
    path: `/auth/loja/barracas/${criada.data.id}`,
    token: authLoja.access_token,
    body: { ativa: false },
  });
  assert.equal(inativada.status, 200);
  assert.equal(inativada.data.ativa, false);

  const audit = await mockRequest({
    method: "GET",
    path: "/audit/acoes",
    token: authLoja.access_token,
  });
  assert.equal(audit.status, 200);
  const acoes = audit.data.itens.map((ev) => ev.acao);
  assert.ok(acoes.includes("BARRACA_CRIADA"));
  assert.ok(acoes.includes("BARRACA_ATUALIZADA"));

  // RBAC: operador BARRACA não pode acessar /auth/loja/barracas
  const authBarraca = await loginDemo("barraca01", "123456");
  await assert.rejects(
    () =>
      mockRequest({
        method: "GET",
        path: "/auth/loja/barracas",
        token: authBarraca.access_token,
      }),
    (err) => err && err.status === 403
  );
});

test("Modo Fila Async (202 Accepted) consome saldo central sem exigir cota Escrow e preserva cotas", async () => {
  const auth = await loginDemo("barraca01", "123456");
  const token = auth.access_token;
  const terminalId = "terminal-teste-async";

  // Catálogo inicial: Coxinha (20 disp, 0 reservada), Agua mineral (10 disp, 0 reservada)
  const prodsAntes = await mockRequest({ method: "GET", path: "/produtos", token });
  const coxinha = prodsAntes.data.find((p) => p.nome === "Coxinha");
  const agua = prodsAntes.data.find((p) => p.nome === "Agua mineral");
  assert.equal(coxinha.quantidade_disponivel, 20);
  assert.equal(agua.quantidade_disponivel, 10);

  // 1) Venda assíncrona SEM nenhuma cota alocada deve funcionar direto sobre o saldo central
  const asyncResp = await mockRequest({
    method: "POST",
    path: "/pedidos/async",
    token,
    body: {
      itens: [{ item_id: coxinha.id, quantidade: 2, preco_unitario: "5.50" }],
    },
  });
  assert.equal(asyncResp.status, 202);
  assert.equal(asyncResp.data.status, "ENFILEIRADO");
  assert.ok(asyncResp.data.pedido_id);

  // Consulta de status do pedido (fallback/SSE) retorna CONFIRMADO
  const statusResp = await mockRequest({
    method: "GET",
    path: `/pedidos/${asyncResp.data.pedido_id}`,
    token,
  });
  assert.equal(statusResp.status, 200);
  assert.equal(statusResp.data.status, "CONFIRMADO");
  assert.equal(statusResp.data.total, "11.00");

  // Saldo central de Coxinha caiu de 20 para 18, sem mexer em cotas/reservas
  const prodsDepoisAsync = await mockRequest({ method: "GET", path: "/produtos", token });
  const coxinhaDepois = prodsDepoisAsync.data.find((p) => p.id === coxinha.id);
  assert.equal(coxinhaDepois.quantidade_disponivel, 18);
  assert.equal(coxinhaDepois.quantidade_reservada, 0);

  // 2) Cenário de borda: alocar 100% da Agua mineral (10 un) zera o saldo central -> 409 no /pedidos/async
  const alocResp = await mockRequest({
    method: "POST",
    path: "/estoque/cotas/alocar",
    token,
    body: {
      terminal_id: terminalId,
      itens: [{ item_id: agua.id, quantidade: 10 }],
    },
  });
  assert.equal(alocResp.status, 200);

  await assert.rejects(
    () =>
      mockRequest({
        method: "POST",
        path: "/pedidos/async",
        token,
        body: {
          itens: [{ item_id: agua.id, quantidade: 1, preco_unitario: "3.00" }],
        },
      }),
    (err) => err && err.status === 409
  );

  // 3) Venda Escrow offline usando a cota de Agua mineral continua funcionando normalmente
  const syncResp = await mockRequest({
    method: "POST",
    path: "/pedidos/sincronizar-offline",
    token,
    body: {
      terminal_id: terminalId,
      vendas: [
        {
          pedido_id: "99999999-9999-4999-8999-999999999999",
          itens: [{ item_id: agua.id, quantidade: 3, preco_unitario: 3.0 }],
        },
      ],
    },
  });
  assert.equal(syncResp.status, 200);
  assert.equal(syncResp.data.resultados[0].status, "SINCRONIZADO");
  const cotaAgua = syncResp.data.cotas.find((c) => c.item_id === agua.id);
  assert.equal(cotaAgua.quantidade_alocada, 7);
});

test("ADMIN Lojas: lista, cria, alterna status e bloqueia acesso de LOJA com 403", async () => {
  const authAdmin = await loginDemo("admin", "admin123");
  assert.equal(authAdmin.role, "ADMIN");

  const listInicial = await mockRequest({
    method: "GET",
    path: "/auth/admin/lojas",
    token: authAdmin.access_token,
  });
  assert.equal(listInicial.status, 200);
  assert.equal(listInicial.data.length, 1);
  assert.equal(listInicial.data[0].total_barracas, 2);

  const criada = await mockRequest({
    method: "POST",
    path: "/auth/admin/lojas",
    token: authAdmin.access_token,
    body: { nome: "Feira Central", slug: "feira-central", ativa: true },
  });
  assert.equal(criada.status, 201);
  assert.equal(criada.data.slug, "feira-central");
  assert.equal(criada.data.total_barracas, 0);

  // Slug duplicado -> 409
  await assert.rejects(
    () =>
      mockRequest({
        method: "POST",
        path: "/auth/admin/lojas",
        token: authAdmin.access_token,
        body: { nome: "Outra Feira", slug: "feira-central", ativa: true },
      }),
    (err) => err && err.status === 409
  );

  // Desativar loja -> 200
  const desativada = await mockRequest({
    method: "PATCH",
    path: `/auth/admin/lojas/${criada.data.id}`,
    token: authAdmin.access_token,
    body: { ativa: false },
  });
  assert.equal(desativada.status, 200);
  assert.equal(desativada.data.ativa, false);

  // Slug em maiúsculas deve ser rejeitado (422) como no backend
  await assert.rejects(
    () =>
      mockRequest({
        method: "POST",
        path: "/auth/admin/lojas",
        token: authAdmin.access_token,
        body: { nome: "Loja Maiuscula", slug: "Feira-Central", ativa: true },
      }),
    (err) => err && err.status === 422
  );

  // Vincular nova barraca à loja criada via loja_id incrementa total_barracas
  const barracaVinculada = await mockRequest({
    method: "POST",
    path: "/auth/admin/barracas",
    token: authAdmin.access_token,
    body: { nome: "Barraca Feira 01", login: "feira01", senha: "senha1234", loja_id: criada.data.id },
  });
  assert.equal(barracaVinculada.status, 201);
  assert.equal(barracaVinculada.data.loja_id, criada.data.id);

  const listDepois = await mockRequest({
    method: "GET",
    path: "/auth/admin/lojas",
    token: authAdmin.access_token,
  });
  const lojaCriadaAtual = listDepois.data.find((l) => l.id === criada.data.id);
  assert.equal(lojaCriadaAtual.total_barracas, 1);

  // RBAC: perfil LOJA não pode acessar /auth/admin/lojas -> 403
  const authLoja = await loginDemo("loja", "loja123");
  await assert.rejects(
    () =>
      mockRequest({
        method: "GET",
        path: "/auth/admin/lojas",
        token: authLoja.access_token,
      }),
    (err) => err && err.status === 403
  );
});

test("Loja desativada bloqueia login e refresh de BARRACA (paridade com backend)", async () => {
  const authAdmin = await loginDemo("admin", "admin123");
  const authBarracaAntes = await loginDemo("barraca01", "123456");
  assert.equal(authBarracaAntes.role, "BARRACA");

  const lojas = await mockRequest({
    method: "GET",
    path: "/auth/admin/lojas",
    token: authAdmin.access_token,
  });
  const lojaDemoId = lojas.data[0].id;

  // Desativa a loja padrão
  const patch = await mockRequest({
    method: "PATCH",
    path: `/auth/admin/lojas/${lojaDemoId}`,
    token: authAdmin.access_token,
    body: { ativa: false },
  });
  assert.equal(patch.status, 200);

  // Login de BARRACA pertencente à loja desativada deve retornar 403
  await assert.rejects(
    () =>
      mockRequest({
        method: "POST",
        path: "/auth/login",
        body: { login: "barraca01", senha: "123456" },
      }),
    (err) => err && err.status === 403
  );

  // Refresh de BARRACA com token antigo da loja desativada deve falhar (403)
  await assert.rejects(
    () =>
      mockRequest({
        method: "POST",
        path: "/auth/refresh",
        body: { refresh_token: authBarracaAntes.refresh_token },
      }),
    (err) => err && err.status === 403
  );

  // Access token antigo de BARRACA deve ser rejeitado (403) em TODAS as rotas autenticadas
  for (const rota of ["/auth/me", "/produtos", "/estoque/cotas/term-1", "/audit/acoes"]) {
    await assert.rejects(
      () =>
        mockRequest({
          method: "GET",
          path: rota,
          token: authBarracaAntes.access_token,
        }),
      (err) => err && err.status === 403,
      `Rota ${rota} deveria rejeitar access token de loja desativada`
    );
  }

  // Reativar a loja NÃO pode ressuscitar o refresh token antigo nem o access token antigo
  const reativada = await mockRequest({
    method: "PATCH",
    path: `/auth/admin/lojas/${lojaDemoId}`,
    token: authAdmin.access_token,
    body: { ativa: true },
  });
  assert.equal(reativada.status, 200);

  await assert.rejects(
    () =>
      mockRequest({
        method: "POST",
        path: "/auth/refresh",
        body: { refresh_token: authBarracaAntes.refresh_token },
      }),
    (err) => err && err.status === 403
  );
  await assert.rejects(
    () =>
      mockRequest({
        method: "GET",
        path: "/produtos",
        token: authBarracaAntes.access_token,
      }),
    (err) => err && err.status === 403
  );

  // Novo login após reativação emite nova sessão válida (200)
  const authBarracaNovo = await loginDemo("barraca01", "123456");
  const prodsNovo = await mockRequest({
    method: "GET",
    path: "/produtos",
    token: authBarracaNovo.access_token,
  });
  assert.equal(prodsNovo.status, 200);
});

test("OAuth BARRACA: bloqueia callback com loja inativa, revoga token antigo e funciona após reativar", async () => {
  const authAdmin = await loginDemo("admin", "admin123");
  const lojas = await mockRequest({
    method: "GET",
    path: "/auth/admin/lojas",
    token: authAdmin.access_token,
  });
  const lojaDemoId = lojas.data[0].id;

  const fazerOAuthGoogle = () =>
    mockRequest({
      method: "POST",
      path: "/auth/oauth/google/callback",
      body: { code: "demo-code", state: "demo-state", code_verifier: "demo-verifier" },
    });

  // 1) Token OAuth emitido antes da desativação funciona
  const oauthAntes = await fazerOAuthGoogle();
  assert.equal(oauthAntes.status, 200);
  assert.equal(oauthAntes.data.loja_id, lojaDemoId);
  const p1 = await mockRequest({ method: "GET", path: "/produtos", token: oauthAntes.data.access_token });
  assert.equal(p1.status, 200);

  // 2) Desativar loja bloqueia novo callback OAuth (403) e revoga token OAuth antigo (403)
  await mockRequest({
    method: "PATCH",
    path: `/auth/admin/lojas/${lojaDemoId}`,
    token: authAdmin.access_token,
    body: { ativa: false },
  });
  await assert.rejects(() => fazerOAuthGoogle(), (err) => err && err.status === 403);
  await assert.rejects(
    () => mockRequest({ method: "GET", path: "/produtos", token: oauthAntes.data.access_token }),
    (err) => err && err.status === 403
  );

  // 3) Reativar loja: token OAuth antigo continua revogado (403), mas novo login OAuth volta a acessar /produtos (200)
  await mockRequest({
    method: "PATCH",
    path: `/auth/admin/lojas/${lojaDemoId}`,
    token: authAdmin.access_token,
    body: { ativa: true },
  });
  await assert.rejects(
    () => mockRequest({ method: "GET", path: "/produtos", token: oauthAntes.data.access_token }),
    (err) => err && err.status === 403
  );
  const oauthDepois = await fazerOAuthGoogle();
  assert.equal(oauthDepois.status, 200);
  const p2 = await mockRequest({ method: "GET", path: "/produtos", token: oauthDepois.data.access_token });
  assert.equal(p2.status, 200);
});

test("HTML: pattern do slug compila com flag /v (Chromium/Edge) e respeita maxlength", () => {
  const html = fs.readFileSync(path.join(__dirname, "..", "index.html"), "utf8");
  const slugInput = html.match(/<input[^>]*id="admin-nova-loja-slug"[^>]*>/);
  assert.ok(slugInput, "Input #admin-nova-loja-slug deve existir");
  const patternMatch = slugInput[0].match(/pattern="([^"]+)"/);
  assert.ok(patternMatch, "Input #admin-nova-loja-slug deve ter atributo pattern");
  const re = new RegExp(`^(?:${patternMatch[1]})$`, "v");
  assert.equal(re.test("feira-central"), true);
  assert.equal(re.test("Feira-Central"), false);
  assert.equal(re.test("-invalido"), false);
  assert.ok(slugInput[0].includes('maxlength="80"'), "Slug deve ter maxlength=80");

  const nomeInput = html.match(/<input[^>]*id="admin-nova-loja-nome"[^>]*>/);
  assert.ok(nomeInput && nomeInput[0].includes('maxlength="120"'), "Nome da loja deve ter maxlength=120");
});

test("Perfil LOJA consulta produtos e pedidos (faturamento) das suas barracas e recebe 403 para outra loja", async () => {
  const authAdmin = await loginDemo("admin", "admin123");
  const authLoja = await loginDemo("loja", "loja123");
  const authB1 = await loginDemo("barraca01", "123456");

  // Faz 1 venda na barraca01 (2 Coxinhas = R$ 11.00)
  const prodsB1 = await mockRequest({ method: "GET", path: "/produtos", token: authB1.access_token });
  const coxinha = prodsB1.data.find((p) => p.nome === "Coxinha");
  const venda = await mockRequest({
    method: "POST",
    path: "/pedidos/async",
    token: authB1.access_token,
    body: { itens: [{ item_id: coxinha.id, quantidade: 2, preco_unitario: "5.50" }] },
  });
  assert.equal(venda.status, 202);

  // LOJA consulta produtos e pedidos da barraca01 -> 200 com faturamento 11.00
  const lojaProds = await mockRequest({
    method: "GET",
    path: `/produtos?barraca_id=${authB1.barraca_id}`,
    token: authLoja.access_token,
  });
  assert.equal(lojaProds.status, 200);
  assert.ok(lojaProds.data.length >= 4);

  const lojaPeds = await mockRequest({
    method: "GET",
    path: `/pedidos?barraca_id=${authB1.barraca_id}&limit=100`,
    token: authLoja.access_token,
  });
  assert.equal(lojaPeds.status, 200);
  assert.equal(lojaPeds.data.total, 1);
  assert.equal(lojaPeds.data.items[0].total, "11.00");

  // Cria uma 2ª loja + barraca nela pelo ADMIN e confirma que loja01 recebe 403 ao tentar inspecioná-la
  const loja2 = await mockRequest({
    method: "POST",
    path: "/auth/admin/lojas",
    token: authAdmin.access_token,
    body: { nome: "Outra Loja", slug: "outra-loja", ativa: true },
  });
  const bOutra = await mockRequest({
    method: "POST",
    path: "/auth/admin/barracas",
    token: authAdmin.access_token,
    body: { nome: "Barraca Outra", login: "outra01", senha: "senha1234", loja_id: loja2.data.id },
  });

  await assert.rejects(
    () =>
      mockRequest({
        method: "GET",
        path: `/produtos?barraca_id=${bOutra.data.id}`,
        token: authLoja.access_token,
      }),
    (err) => err && err.status === 403
  );
  await assert.rejects(
    () =>
      mockRequest({
        method: "GET",
        path: `/pedidos?barraca_id=${bOutra.data.id}`,
        token: authLoja.access_token,
      }),
    (err) => err && err.status === 403
  );
});

test("Modo Demo: sync offline persiste total/itens/status e paginação >100 pedidos não trunca faturamento", async () => {
  const authLoja = await loginDemo("loja", "loja123");
  const authB1 = await loginDemo("barraca01", "123456");
  const prods = await mockRequest({ method: "GET", path: "/produtos", token: authB1.access_token });
  const coxinha = prods.data.find((p) => p.nome === "Coxinha");

  // 1) Venda offline sincronizada grava total, itens e status CONFIRMADO
  const tid = "term-sync-faturamento";
  await mockRequest({
    method: "POST",
    path: "/estoque/cotas/alocar",
    token: authB1.access_token,
    body: { terminal_id: tid, itens: [{ item_id: coxinha.id, quantidade: 2 }] },
  });
  const sync = await mockRequest({
    method: "POST",
    path: "/pedidos/sincronizar-offline",
    token: authB1.access_token,
    body: {
      terminal_id: tid,
      vendas: [
        {
          pedido_id: "77777777-7777-4777-8777-777777777771",
          criado_em_offline: new Date().toISOString(),
          itens: [{ item_id: coxinha.id, quantidade: 2, preco_unitario: "5.50" }],
        },
      ],
    },
  });
  assert.equal(sync.status, 200);
  const pedsSync = await mockRequest({
    method: "GET",
    path: `/pedidos?barraca_id=${authB1.barraca_id}&limit=100`,
    token: authLoja.access_token,
  });
  assert.equal(pedsSync.data.total, 1);
  assert.equal(pedsSync.data.items[0].status, "CONFIRMADO");
  assert.equal(pedsSync.data.items[0].total, "11.00");
  assert.equal(pedsSync.data.items[0].itens.length, 1);

  // 2) Simula 105 pedidos na barraca para validar paginação completa (offset 0 + offset 100)
  const raw = JSON.parse(globalThis.localStorage.getItem("caixanamao_demo_backend_v1"));
  for (let i = 0; i < 104; i += 1) {
    raw.pedidos.push({
      id: `00000000-0000-4000-8000-${String(i + 1).padStart(12, "0")}`,
      pedido_id: `00000000-0000-4000-8000-${String(i + 1).padStart(12, "0")}`,
      barraca_id: authB1.barraca_id,
      status: "CONFIRMADO",
      total: "10.00",
      itens: [{ item_id: coxinha.id, quantidade: 1, preco_unitario: "10.00" }],
      criado_em: new Date().toISOString(),
    });
  }
  globalThis.localStorage.setItem("caixanamao_demo_backend_v1", JSON.stringify(raw));

  const pag1 = await mockRequest({
    method: "GET",
    path: `/pedidos?barraca_id=${authB1.barraca_id}&limit=100&offset=0`,
    token: authLoja.access_token,
  });
  const pag2 = await mockRequest({
    method: "GET",
    path: `/pedidos?barraca_id=${authB1.barraca_id}&limit=100&offset=100`,
    token: authLoja.access_token,
  });
  assert.equal(pag1.data.total, 105);
  assert.equal(pag1.data.items.length, 100);
  assert.equal(pag2.data.items.length, 5);
  const somaTotal = [...pag1.data.items, ...pag2.data.items].reduce((acc, p) => acc + Number(p.total), 0);
  assert.equal(somaTotal, 1051);
});
