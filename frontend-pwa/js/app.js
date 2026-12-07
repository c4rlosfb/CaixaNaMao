/* Controlador principal do CaixaNaMao PWA (Issue #53 / Issue #64) */

import { api, configurarClienteApi, isOffline } from "./api.js";
import {
  atualizarCotasLocaisAposSync,
  atualizarStatusVendasSync,
  gerarUUID,
  getApiBaseUrl,
  getSessaoValor,
  limparSessaoAuth,
  limparVendasSincronizadas,
  listarCatalogoCotas,
  listarFilaVendas,
  listarVendasPendentes,
  obterOuCriarTerminalId,
  registrarVendaOfflineAtomica,
  salvarCatalogoCotas,
  setApiBaseUrl,
  setSessaoValor,
} from "./db.js";
import {
  decodificarClaimsJwt,
  formatarProvedorOAuth,
  gerarCodeChallengeS256,
  gerarCodeVerifier,
  lerEstadoPkce,
  limparEstadoPkce,
  obterRedirectUriAtual,
  salvarEstadoPkce,
} from "./oauth.js";

const state = {
  terminalId: "",
  auth: null, // { access_token, refresh_token, role, barraca_id, nome_barraca, login, actor_nome, actor_email, oauth_provider, auth_method }
  modoOfflineForcado: false,
  modoDemoLocal: false,
  catalogo: [],
  carrinho: new Map(), // item_id -> { item_id, nome, preco, quantidade }
  filaVendas: [],
  adminBarracas: [],
  adminCotas: [],
  auditoriaPdv: [],
  auditoriaAdmin: [],
  sincronizando: false,
  syncReexecutar: false,
};

const $ = (id) => document.getElementById(id);

function esc(valor) {
  return String(valor ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function moeda(valor) {
  return Number(valor || 0).toLocaleString("pt-BR", { style: "currency", currency: "BRL" });
}

function toast(mensagem, tipo = "info") {
  const box = $("toast-container");
  const el = document.createElement("div");
  el.className = `toast ${tipo}`;
  el.textContent = mensagem;
  box.appendChild(el);
  setTimeout(() => el.remove(), 4200);
}

function registrarServiceWorker() {
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("./sw.js").catch((err) => {
      console.warn("Service Worker nao registrado:", err);
    });
  }
}

function atualizarBarraStatus() {
  const offline = isOffline();
  const badge = $("badge-conectividade");
  const btnOffline = $("btn-toggle-offline");
  const avisoPdv = $("aviso-offline-pdv");

  if (offline) {
    badge.className = "badge badge-offline";
    badge.textContent = "🟠 OFFLINE (Modo Avião)";
  } else {
    badge.className = "badge badge-online";
    badge.textContent = "🟢 ONLINE";
  }

  btnOffline.textContent = state.modoOfflineForcado ? "Desativar Offline Forçado" : "Forçar Modo Offline";
  if (avisoPdv) avisoPdv.classList.toggle("hidden", !offline);
  const avisoAuditPdv = $("aviso-offline-audit-pdv");
  const avisoAuditAdmin = $("aviso-offline-audit-admin");
  if (avisoAuditPdv) avisoAuditPdv.classList.toggle("hidden", !offline);
  if (avisoAuditAdmin) avisoAuditAdmin.classList.toggle("hidden", !offline);

  const pendentes = state.filaVendas.filter((v) => v.status === "PENDENTE_SYNC" || v.status === "ERRO").length;
  $("badge-fila-sync").textContent = `Fila de Sync: ${pendentes} venda(s) pendente(s)`;

  const curto = state.terminalId ? state.terminalId.slice(0, 8) : "--------";
  $("badge-terminal-curto").textContent = `TID: ${curto}`;
  $("login-terminal-id").textContent = state.terminalId;

  const btnCatalogo = $("btn-atualizar-catalogo");
  const btnCota = $("btn-abrir-modal-cota");
  const btnDevolver = $("btn-devolver-cota");
  const btnSync = $("btn-sincronizar-agora");
  if (btnCatalogo) btnCatalogo.disabled = offline;
  if (btnCota) btnCota.disabled = offline;
  if (btnDevolver) btnDevolver.disabled = offline;
  if (btnSync) btnSync.disabled = offline || pendentes === 0 || state.sincronizando;
}

function renderizarTelas() {
  const telaLogin = $("tela-login");
  const telaPdv = $("tela-pdv");
  const telaAdmin = $("tela-admin");
  const badgeUser = $("badge-usuario");
  const btnSair = $("btn-sair");

  telaLogin.classList.add("hidden");
  telaPdv.classList.add("hidden");
  telaAdmin.classList.add("hidden");

  if (!state.auth) {
    telaLogin.classList.remove("hidden");
    badgeUser.classList.add("hidden");
    btnSair.classList.add("hidden");
    atualizarBarraStatus();
    return;
  }

  btnSair.classList.remove("hidden");
  badgeUser.classList.remove("hidden");
  if (state.auth.auth_method === "oauth2") {
    const provedor = formatarProvedorOAuth(state.auth.oauth_provider);
    const ator = state.auth.actor_nome || state.auth.actor_email || state.auth.login || "Operador";
    const prefixo = state.auth.role === "ADMIN" ? "👑 ADMIN" : `🏪 ${state.auth.nome_barraca || "Barraca"}`;
    badgeUser.className = "badge badge-oauth";
    badgeUser.textContent = `🔐 ${ator} • OAuth: ${provedor} (${prefixo})`;
    badgeUser.title = `${state.auth.actor_email || ator} | Método: OAuth 2.0 (${provedor}) | Perfil: ${state.auth.role}`;
  } else {
    badgeUser.className = "badge";
    badgeUser.textContent =
      state.auth.role === "ADMIN"
        ? "👑 ADMIN"
        : `🏪 ${state.auth.nome_barraca || state.auth.login || "Barraca"}`;
    badgeUser.title = `Perfil: ${state.auth.role} | Login local`;
  }

  if (state.auth.role === "ADMIN") {
    telaAdmin.classList.remove("hidden");
  } else {
    telaPdv.classList.remove("hidden");
    $("pdv-titulo-barraca").textContent = `PDV — ${state.auth.nome_barraca || "Barraca"}`;
    renderizarCatalogo();
    renderizarCarrinho();
    renderizarFilaSync();
  }
  atualizarBarraStatus();
}

function renderizarCatalogo() {
  const container = $("pdv-catalogo");
  if (!state.catalogo.length) {
    container.innerHTML = `<div class="alert alert-info">Nenhum item carregado. Clique em <strong>Atualizar Catálogo</strong> e depois em <strong>Puxar Cota</strong>.</div>`;
    return;
  }

  container.innerHTML = state.catalogo
    .map((item) => {
      const noCarrinho = state.carrinho.get(item.item_id)?.quantidade || 0;
      const cotaRestante = Math.max(0, Number(item.cota_local_disponivel || 0) - noCarrinho);
      const classeZero = Number(item.cota_local_disponivel || 0) <= 0 ? "sem-cota" : "";
      const classeValor = cotaRestante > 0 ? "ok" : "zero";

      return `
        <article class="product-card ${classeZero}">
          <div class="product-top">
            <h4 class="product-name">${esc(item.nome)}</h4>
            <span class="product-price">${moeda(item.preco)}</span>
          </div>
          <p class="product-desc">${esc(item.descricao || "")}</p>
          <div class="quota-box">
            <div>
              <span style="color:var(--text-muted);">Cota Local</span>
              <span class="quota-val ${classeValor}">${cotaRestante} un</span>
            </div>
            <div>
              <span style="color:var(--text-muted);">Saldo Central</span>
              <span class="quota-val">${Number(item.saldo_geral_conhecido ?? 0)} un</span>
            </div>
          </div>
          <button type="button" class="btn btn-primary btn-sm btn-add-item" data-item-id="${esc(item.item_id)}" ${cotaRestante <= 0 ? "disabled" : ""}>
            ${cotaRestante <= 0 ? "Sem Cota Local" : "+ Adicionar à Venda"}
          </button>
        </article>
      `;
    })
    .join("");
}

function renderizarCarrinho() {
  const lista = $("pdv-carrinho");
  const totalEl = $("pdv-total-carrinho");
  const btnConfirmar = $("btn-confirmar-venda");

  const itens = Array.from(state.carrinho.values());
  if (!itens.length) {
    lista.innerHTML = `<p class="card-subtitle">Nenhum item selecionado.</p>`;
    totalEl.textContent = moeda(0);
    btnConfirmar.disabled = true;
    return;
  }

  let total = 0;
  lista.innerHTML = itens
    .map((it) => {
      const sub = Number(it.preco) * Number(it.quantidade);
      total += sub;
      return `
        <div class="cart-item">
          <div>
            <strong>${esc(it.nome)}</strong><br />
            <span class="card-subtitle">${it.quantidade}x ${moeda(it.preco)}</span>
          </div>
          <div class="row-inline">
            <strong>${moeda(sub)}</strong>
            <button type="button" class="btn btn-outline btn-sm btn-rem-item" data-item-id="${esc(it.item_id)}">-1</button>
          </div>
        </div>
      `;
    })
    .join("");

  totalEl.textContent = moeda(total);
  btnConfirmar.disabled = false;
}

function badgeStatusVenda(status) {
  if (status === "SINCRONIZADO" || status === "SINCRONIZADO_ANTERIORMENTE") {
    return `<span class="badge badge-online">${esc(status)}</span>`;
  }
  if (status === "ERRO") {
    return `<span class="badge badge-danger">ERRO</span>`;
  }
  return `<span class="badge badge-offline">PENDENTE_SYNC</span>`;
}

function renderizarFilaSync() {
  const tbody = $("tabela-fila-sync");
  if (!state.filaVendas.length) {
    tbody.innerHTML = `<tr><td colspan="6" style="text-align:center; color:var(--text-dim);">Nenhuma venda registrada neste aparelho ainda.</td></tr>`;
    return;
  }

  tbody.innerHTML = state.filaVendas
    .map((v) => {
      const hora = new Date(v.criado_em_offline).toLocaleTimeString("pt-BR");
      const resumoItens = (v.itens || []).map((i) => `${i.quantidade}x ${esc(i.nome || i.item_id.slice(0, 6))}`).join(", ");
      const cid = v.correlation_id
        ? `<span class="mono">${esc(v.correlation_id)}</span>`
        : `<span style="color:var(--text-dim);">aguardando sync</span>`;
      return `
        <tr>
          <td>${esc(hora)}</td>
          <td class="mono" title="${esc(v.pedido_id)}">${esc(v.pedido_id.slice(0, 13))}…</td>
          <td>${resumoItens}</td>
          <td><strong>${moeda(v.total)}</strong></td>
          <td>${badgeStatusVenda(v.status)}</td>
          <td>${cid}</td>
        </tr>
      `;
    })
    .join("");
}

async function sincronizarCatalogoECotasOnline() {
  if (!state.auth || state.auth.role !== "BARRACA" || isOffline()) return;
  const [prodResp, cotasResp, vendasPendentes] = await Promise.all([
    api.listarProdutos(),
    api.listarCotasTerminal(state.terminalId).catch(() => ({ data: { cotas: [] } })),
    listarVendasPendentes(state.auth.barraca_id),
  ]);

  const produtos = Array.isArray(prodResp.data) ? prodResp.data : [];
  const cotas = Array.isArray(cotasResp.data?.cotas) ? cotasResp.data.cotas : [];
  const mapaCotas = new Map(cotas.map((c) => [c.item_id, c]));

  // Preserva abatimentos locais de vendas pendentes ainda nao sincronizadas com o servidor
  const abatimentosPendentes = new Map();
  for (const venda of vendasPendentes) {
    for (const item of venda.itens || []) {
      const atual = abatimentosPendentes.get(item.item_id) || 0;
      abatimentosPendentes.set(item.item_id, atual + Number(item.quantidade || 0));
    }
  }

  const consolidado = produtos.map((p) => {
    const itemId = p.id || p.item_id;
    const cota = mapaCotas.get(itemId);
    const cotaServidor = cota ? Number(cota.quantidade_alocada ?? 0) : 0;
    const pendenteLocal = abatimentosPendentes.get(itemId) || 0;
    return {
      item_id: itemId,
      barraca_id: state.auth.barraca_id,
      nome: p.nome,
      descricao: p.descricao || "",
      preco: Number(p.preco),
      saldo_geral_conhecido: Number(p.quantidade_disponivel ?? 0),
      cota_local_disponivel: Math.max(0, cotaServidor - pendenteLocal),
      expira_em: cota ? cota.expira_em : null,
      atualizado_em: new Date().toISOString(),
    };
  });

  await salvarCatalogoCotas(consolidado);
  state.catalogo = await listarCatalogoCotas();
  renderizarCatalogo();
}

async function confirmarVendaLocal() {
  if (!state.auth || !state.carrinho.size) return;
  const itens = Array.from(state.carrinho.values()).map((i) => ({
    item_id: i.item_id,
    nome: i.nome,
    quantidade: Number(i.quantidade),
    preco_unitario: Number(i.preco),
  }));
  const total = itens.reduce((acc, it) => acc + it.quantidade * it.preco_unitario, 0);

  try {
    const venda = {
      pedido_id: gerarUUID(),
      terminal_id: state.terminalId,
      barraca_id: state.auth.barraca_id,
      itens,
      total,
      criado_em_offline: new Date().toISOString(),
    };
    await registrarVendaOfflineAtomica(venda);
    state.carrinho.clear();
    state.catalogo = await listarCatalogoCotas();
    state.filaVendas = await listarFilaVendas(state.auth.barraca_id);
    renderizarCatalogo();
    renderizarCarrinho();
    renderizarFilaSync();
    atualizarBarraStatus();
    if (isOffline()) {
      toast(`Venda registrada offline (${venda.pedido_id.slice(0, 8)}). Aguardando reconexão.`, "success");
    } else {
      toast(`Venda registrada (${venda.pedido_id.slice(0, 8)}). Sincronizando...`, "success");
      void sincronizarFilaAgora({ silencioso: true });
    }
  } catch (err) {
    toast(err.message || "Falha ao registrar venda local.", "error");
  }
}

async function sincronizarFilaAgora({ silencioso = false } = {}) {
  if (!state.auth || state.auth.role !== "BARRACA" || isOffline()) return;
  if (state.sincronizando) {
    state.syncReexecutar = true;
    return;
  }
  const pendentes = await listarVendasPendentes(state.auth.barraca_id);
  if (!pendentes.length) {
    if (!silencioso) toast("Não há vendas pendentes para sincronizar.", "info");
    return;
  }

  state.sincronizando = true;
  state.syncReexecutar = false;
  let syncConcluidoSemErro = false;
  atualizarBarraStatus();

  try {
    const payload = {
      terminal_id: state.terminalId,
      vendas: pendentes.map((v) => ({
        pedido_id: v.pedido_id,
        criado_em_offline: v.criado_em_offline,
        itens: v.itens.map((i) => ({
          item_id: i.item_id,
          quantidade: i.quantidade,
          preco_unitario: i.preco_unitario,
        })),
      })),
      devolver_cota_restante: false,
    };

    const resp = await api.sincronizarVendasOffline(payload);
    const resultados = resp.data?.resultados || pendentes.map((v) => ({ pedido_id: v.pedido_id, status: "SINCRONIZADO" }));
    await atualizarStatusVendasSync(resultados, resp.correlationId);
    if (resp.data?.cotas) {
      await atualizarCotasLocaisAposSync(resp.data.cotas);
    } else {
      await sincronizarCatalogoECotasOnline();
    }

    state.catalogo = await listarCatalogoCotas();
    state.filaVendas = await listarFilaVendas(state.auth.barraca_id);
    renderizarCatalogo();
    renderizarFilaSync();
    const okCount = resultados.filter(
      (r) => r.status === "SINCRONIZADO" || r.status === "SINCRONIZADO_ANTERIORMENTE"
    ).length;
    const errCount = resultados.length - okCount;
    if (errCount > 0) {
      toast(
        `Sync concluído com avisos: ${okCount} sincronizada(s), ${errCount} com erro — Correlation-ID: ${resp.correlationId}`,
        "warning"
      );
    } else {
      toast(`Lote sincronizado (${okCount} venda(s)) — Correlation-ID: ${resp.correlationId}`, "success");
    }
    syncConcluidoSemErro = true;
  } catch (err) {
    toast(`Falha na sincronização: ${err.message || "Erro desconhecido"}`, "error");
  } finally {
    state.sincronizando = false;
    atualizarBarraStatus();
    if (syncConcluidoSemErro && state.syncReexecutar && !isOffline() && state.auth?.role === "BARRACA") {
      state.syncReexecutar = false;
      void sincronizarFilaAgora({ silencioso: true });
    } else {
      state.syncReexecutar = false;
    }
  }
}

function abrirModalPuxarCota() {
  if (!state.catalogo.length) {
    toast("Atualize o catálogo antes de puxar cotas.", "warning");
    return;
  }
  const lista = $("modal-cota-lista");
  lista.innerHTML = state.catalogo
    .map(
      (item) => `
      <div class="quota-alloc-row">
        <div>
          <strong>${esc(item.nome)}</strong><br />
          <span class="card-subtitle">Disponível na barraca: ${item.saldo_geral_conhecido} un | Cota atual: ${item.cota_local_disponivel} un</span>
        </div>
        <input class="input input-alloc-qtd" type="number" min="0" max="${Number(item.saldo_geral_conhecido)}" value="${item.saldo_geral_conhecido > 0 ? Math.min(5, item.saldo_geral_conhecido) : 0}" data-item-id="${esc(item.item_id)}" />
      </div>
    `
    )
    .join("");
  $("modal-cota").classList.remove("hidden");
}

function fecharModalCota() {
  $("modal-cota").classList.add("hidden");
  const lista = $("modal-cota-lista");
  if (lista) lista.innerHTML = "";
}

async function onTokenRefreshed(novosDados) {
  if (!state.auth || !novosDados?.access_token) return;
  state.auth = {
    ...state.auth,
    access_token: novosDados.access_token,
    refresh_token: novosDados.refresh_token || state.auth.refresh_token || null,
  };
  await setSessaoValor("auth", state.auth);
}

async function encerrarSessaoLocal({ motivo = null } = {}) {
  fecharModalCota();
  fecharModalDevolverCota();
  await limparSessaoAuth();
  limparEstadoPkce();
  state.auth = null;
  state.catalogo = [];
  state.filaVendas = [];
  state.auditoriaPdv = [];
  state.auditoriaAdmin = [];
  state.syncReexecutar = false;
  state.carrinho.clear();
  const tbPdv = $("tabela-audit-pdv");
  const tbAdmin = $("tabela-audit-admin");
  if (tbPdv) tbPdv.innerHTML = "";
  if (tbAdmin) tbAdmin.innerHTML = "";
  configurarClienteApi({ token: null, refreshToken: null });
  renderizarTelas();
  if (motivo) {
    toast(motivo, "warning");
  }
}

async function confirmarAlocarCota() {
  const inputs = Array.from(document.querySelectorAll(".input-alloc-qtd"));
  const itens = inputs
    .map((inp) => ({ item_id: inp.dataset.itemId, quantidade: Number(inp.value || 0) }))
    .filter((i) => i.quantidade > 0);

  if (!itens.length) {
    toast("Informe pelo menos 1 unidade para alocar.", "warning");
    return;
  }

  try {
    await api.alocarCota(state.terminalId, itens);
    await sincronizarCatalogoECotasOnline();
    fecharModalCota();
    toast("Cota local alocada com sucesso para este aparelho!", "success");
  } catch (err) {
    toast(`Erro ao alocar cota: ${err.message}`, "error");
  }
}

async function abrirModalDevolverCota() {
  const pendentes = await listarVendasPendentes(state.auth?.barraca_id);
  if (pendentes.length > 0) {
    toast("Sincronize as vendas pendentes antes de devolver a cota restante.", "warning");
    return;
  }
  const itensComCota = state.catalogo.filter((item) => Number(item.cota_local_disponivel || 0) > 0);
  if (!itensComCota.length) {
    toast("Este aparelho não possui cotas ativas para devolver.", "info");
    return;
  }
  const lista = $("modal-devolver-cota-lista");
  lista.innerHTML = itensComCota
    .map((item) => {
      const cotaAtual = Number(item.cota_local_disponivel);
      return `
      <div class="quota-alloc-row">
        <div>
          <strong>${esc(item.nome)}</strong><br />
          <span class="card-subtitle">Cota neste aparelho: ${cotaAtual} un | Saldo da barraca: ${Number(item.saldo_geral_conhecido || 0)} un</span>
        </div>
        <input class="input input-devolver-qtd" type="number" min="0" max="${cotaAtual}" value="0" data-item-id="${esc(item.item_id)}" data-item-nome="${esc(item.nome)}" />
      </div>
    `;
    })
    .join("");
  $("modal-devolver-cota").classList.remove("hidden");
}

function fecharModalDevolverCota() {
  $("modal-devolver-cota").classList.add("hidden");
  const lista = $("modal-devolver-cota-lista");
  if (lista) lista.innerHTML = "";
}

function reconciliarCarrinhoComCotas() {
  let alterou = false;
  for (const [itemId, entry] of Array.from(state.carrinho.entries())) {
    const itemCatalogo = state.catalogo.find((i) => i.item_id === itemId);
    const disponivel = Number(itemCatalogo?.cota_local_disponivel || 0);
    if (disponivel <= 0) {
      state.carrinho.delete(itemId);
      alterou = true;
    } else if (entry.quantidade > disponivel) {
      state.carrinho.set(itemId, { ...entry, quantidade: disponivel });
      alterou = true;
    }
  }
  if (alterou) {
    renderizarCarrinho();
  }
}

async function confirmarDevolverCota() {
  const inputs = Array.from(document.querySelectorAll(".input-devolver-qtd"));
  const itens = [];
  for (const inp of inputs) {
    const qtd = Number(inp.value || 0);
    const max = Number(inp.max || 0);
    if (!Number.isInteger(qtd) || qtd < 0) {
      toast(`Quantidade inválida para "${inp.dataset.itemNome || inp.dataset.itemId}".`, "warning");
      return;
    }
    if (qtd > max) {
      toast(`"${inp.dataset.itemNome || inp.dataset.itemId}" possui apenas ${max} un alocadas neste aparelho.`, "warning");
      return;
    }
    if (qtd > 0) {
      itens.push({ item_id: inp.dataset.itemId, quantidade: qtd });
    }
  }

  if (!itens.length) {
    toast("Informe pelo menos 1 unidade para devolver ou clique em \"Devolver Tudo\".", "warning");
    return;
  }

  try {
    await api.devolverCota(state.terminalId, itens);
    await sincronizarCatalogoECotasOnline();
    reconciliarCarrinhoComCotas();
    fecharModalDevolverCota();
    toast("Cota selecionada devolvida ao estoque da barraca!", "success");
  } catch (err) {
    toast(`Erro ao devolver cota: ${err.message}`, "error");
  }
}

async function confirmarDevolverTudoCota() {
  if (!window.confirm("Devolver TODA a cota não vendida deste aparelho para o saldo geral da barraca?")) {
    return;
  }
  try {
    await api.devolverCota(state.terminalId, []);
    await sincronizarCatalogoECotasOnline();
    reconciliarCarrinhoComCotas();
    fecharModalDevolverCota();
    toast("Toda a cota restante foi devolvida ao estoque da barraca.", "success");
  } catch (err) {
    toast(`Erro ao devolver cota: ${err.message}`, "error");
  }
}

/* --- Funcoes ADMIN --- */
async function carregarBarracasAdmin() {
  try {
    const resp = await api.adminListarBarracas();
    state.adminBarracas = Array.isArray(resp.data) ? resp.data : [];
    renderizarBarracasAdmin();
    preencherSelectBarracasAdmin();
  } catch (err) {
    toast(`Falha ao listar barracas: ${err.message}`, "error");
  }
}

function renderizarBarracasAdmin() {
  const tbody = $("tabela-admin-barracas");
  if (!state.adminBarracas.length) {
    tbody.innerHTML = `<tr><td colspan="5" style="text-align:center;">Nenhuma barraca cadastrada.</td></tr>`;
    return;
  }
  tbody.innerHTML = state.adminBarracas
    .map(
      (b) => `
      <tr>
        <td><strong>${esc(b.nome)}</strong></td>
        <td class="mono">${esc(b.login)}</td>
        <td class="mono">${esc(String(b.id).slice(0, 8))}…</td>
        <td>${b.ativa ? '<span class="badge badge-online">Ativa</span>' : '<span class="badge badge-danger">Inativa</span>'}</td>
        <td class="row-inline">
          <button type="button" class="btn btn-outline btn-sm btn-toggle-barraca" data-id="${esc(b.id)}" data-ativa="${b.ativa ? "1" : "0"}">
            ${b.ativa ? "Desativar" : "Ativar"}
          </button>
          <button type="button" class="btn btn-outline btn-sm btn-reset-senha" data-id="${esc(b.id)}">
            Reset Senha
          </button>
        </td>
      </tr>
    `
    )
    .join("");
}

function preencherSelectBarracasAdmin() {
  const select = $("admin-select-barraca");
  if (!state.adminBarracas.length) {
    select.innerHTML = `<option value="">Nenhuma barraca disponível</option>`;
    return;
  }
  select.innerHTML = state.adminBarracas
    .map((b) => `<option value="${esc(b.id)}">${esc(b.nome)} (${esc(b.login)})</option>`)
    .join("");
}

async function carregarCotasBarracaAdmin() {
  const barracaId = $("admin-select-barraca").value;
  if (!barracaId) return;
  try {
    const resp = await api.adminListarCotasBarraca(barracaId);
    state.adminCotas = Array.isArray(resp.data?.cotas) ? resp.data.cotas : [];
    renderizarCotasAdmin(barracaId);
  } catch (err) {
    toast(`Erro ao consultar cotas: ${err.message}`, "error");
  }
}

function renderizarCotasAdmin(barracaId) {
  const tbody = $("tabela-admin-cotas");
  if (!state.adminCotas.length) {
    tbody.innerHTML = `<tr><td colspan="5" style="text-align:center;">Nenhuma cota ativa alocada para terminais desta barraca.</td></tr>`;
    return;
  }
  tbody.innerHTML = state.adminCotas
    .map((c) => {
      const exp = c.expira_em ? new Date(c.expira_em).toLocaleString("pt-BR") : "-";
      const expirada = c.expira_em && new Date(c.expira_em).getTime() < Date.now();
      return `
        <tr>
          <td class="mono">${esc(c.terminal_id)}</td>
          <td>${esc(c.item_nome || c.item_id)}</td>
          <td><strong>${Number(c.quantidade_alocada)}</strong></td>
          <td>${esc(exp)} ${expirada ? '<span class="badge badge-danger">Expirada</span>' : ""}</td>
          <td>
            <div class="row-inline" style="gap:6px;">
              <button
                type="button"
                class="btn btn-danger btn-sm btn-revogar-cota-item"
                data-barraca="${esc(barracaId)}"
                data-terminal="${esc(c.terminal_id)}"
                data-item-id="${esc(c.item_id)}"
                data-item-nome="${esc(c.item_nome || c.item_id)}"
                data-qtd="${Number(c.quantidade_alocada)}"
              >
                ⚠️ Revogar Item
              </button>
              <button
                type="button"
                class="btn btn-outline btn-sm btn-revogar-cota-terminal"
                data-barraca="${esc(barracaId)}"
                data-terminal="${esc(c.terminal_id)}"
                title="Revoga todas as cotas ativas deste terminal"
              >
                Revogar Terminal
              </button>
            </div>
          </td>
        </tr>
      `;
    })
    .join("");
}

/* --- Eventos --- */
function bindEventos() {
  $("btn-toggle-offline").addEventListener("click", async () => {
    state.modoOfflineForcado = !state.modoOfflineForcado;
    await setSessaoValor("modo_offline_forcado", state.modoOfflineForcado);
    configurarClienteApi({ modoOfflineForcado: state.modoOfflineForcado });
    atualizarBarraStatus();
    if (!isOffline() && state.auth?.role === "BARRACA") {
      sincronizarFilaAgora({ silencioso: true });
    }
  });

  window.addEventListener("online", () => {
    atualizarBarraStatus();
    toast("Conexão restaurada! Verificando fila de sincronização...", "info");
    if (state.auth?.role === "BARRACA" && !state.modoOfflineForcado) {
      sincronizarFilaAgora({ silencioso: true });
    }
  });

  window.addEventListener("offline", () => {
    atualizarBarraStatus();
    toast("Sem internet — operando em Modo Avião com cota local.", "warning");
  });

  $("btn-salvar-api-url").addEventListener("click", async () => {
    const salva = await setApiBaseUrl($("input-api-url").value);
    $("input-api-url").value = salva;
    toast(`URL da API salva: ${salva}`, "success");
  });

  $("btn-testar-health").addEventListener("click", async () => {
    await setApiBaseUrl($("input-api-url").value);
    const statusEl = $("status-health");
    statusEl.textContent = "Testando /health...";
    try {
      const resp = await api.checkHealth();
      statusEl.textContent = `✅ /health OK (HTTP ${resp.status})`;
    } catch (err) {
      statusEl.textContent = `❌ Falha: ${err.message}`;
    }
  });

  $("chk-modo-demo").addEventListener("change", async (e) => {
    state.modoDemoLocal = e.target.checked;
    configurarClienteApi({ modoDemoLocal: state.modoDemoLocal });
    await setSessaoValor("modo_demo_local", state.modoDemoLocal);
  });

  $("form-login").addEventListener("submit", async (e) => {
    e.preventDefault();
    const demoAtivo = Boolean($("chk-modo-demo").checked);
    state.modoDemoLocal = demoAtivo;
    configurarClienteApi({ modoDemoLocal: demoAtivo });
    const login = $("login-usuario").value.trim();
    const senha = $("login-senha").value;
    if (!state.modoDemoLocal) {
      await setApiBaseUrl($("input-api-url").value);
    }

    try {
      const resp = await api.login(login, senha);
      const data = resp.data;
      configurarClienteApi({
        token: data.access_token,
        refreshToken: data.refresh_token || null,
        terminalId: state.terminalId,
        onTokenRefreshed,
        onAuthExpired: () => encerrarSessaoLocal({ motivo: "Sessão expirada. Faça login novamente." }),
      });

      let nomeBarraca = data.nome_barraca || data.nome || "";
      if (!nomeBarraca && data.role === "BARRACA") {
        try {
          const meResp = await api.getMe();
          nomeBarraca = meResp.data?.barraca_nome || meResp.data?.nome || login;
        } catch {
          nomeBarraca = login;
        }
      }

      state.auth = {
        access_token: data.access_token,
        refresh_token: data.refresh_token || null,
        role: data.role,
        barraca_id: data.barraca_id || null,
        nome_barraca: nomeBarraca || (data.role === "ADMIN" ? "Login Mestre (ADMIN)" : login),
        login,
        actor_nome: data.actor_nome || data.nome || nomeBarraca || login,
        actor_email: data.actor_email || data.email || null,
        oauth_provider: data.oauth_provider || null,
        auth_method: data.auth_method || "password",
      };
      await setSessaoValor("auth", state.auth);

      if (state.auth.role === "ADMIN") {
        state.filaVendas = [];
        await carregarBarracasAdmin();
      } else {
        state.filaVendas = await listarFilaVendas(state.auth.barraca_id);
        await sincronizarCatalogoECotasOnline();
      }
      renderizarTelas();
      toast(`Bem-vindo(a), ${state.auth.nome_barraca}!`, "success");
    } catch (err) {
      toast(`Falha no login: ${err.message}`, "error");
    }
  });

  $("btn-sair").addEventListener("click", async () => {
    await encerrarSessaoLocal();
  });

  $("btn-atualizar-catalogo").addEventListener("click", async () => {
    try {
      await sincronizarCatalogoECotasOnline();
      toast("Catálogo e cotas sincronizados com o servidor.", "success");
    } catch (err) {
      toast(`Erro ao atualizar catálogo: ${err.message}`, "error");
    }
  });

  $("pdv-catalogo").addEventListener("click", (e) => {
    const btn = e.target.closest(".btn-add-item");
    if (!btn) return;
    const itemId = btn.dataset.itemId;
    const item = state.catalogo.find((i) => i.item_id === itemId);
    if (!item) return;

    const atual = state.carrinho.get(itemId);
    const qtdAtual = atual ? atual.quantidade : 0;
    if (qtdAtual >= Number(item.cota_local_disponivel || 0)) {
      toast("Limite da cota local atingido para este item.", "warning");
      return;
    }
    state.carrinho.set(itemId, {
      item_id: item.item_id,
      nome: item.nome,
      preco: Number(item.preco),
      quantidade: qtdAtual + 1,
    });
    renderizarCatalogo();
    renderizarCarrinho();
  });

  $("pdv-carrinho").addEventListener("click", (e) => {
    const btn = e.target.closest(".btn-rem-item");
    if (!btn) return;
    const itemId = btn.dataset.itemId;
    const atual = state.carrinho.get(itemId);
    if (!atual) return;
    if (atual.quantidade <= 1) {
      state.carrinho.delete(itemId);
    } else {
      atual.quantidade -= 1;
    }
    renderizarCatalogo();
    renderizarCarrinho();
  });

  $("btn-limpar-carrinho").addEventListener("click", () => {
    state.carrinho.clear();
    renderizarCatalogo();
    renderizarCarrinho();
  });

  $("btn-confirmar-venda").addEventListener("click", confirmarVendaLocal);
  $("btn-sincronizar-agora").addEventListener("click", () => sincronizarFilaAgora({ silencioso: false }));
  $("btn-limpar-sincronizadas").addEventListener("click", async () => {
    await limparVendasSincronizadas(state.auth?.barraca_id);
    state.filaVendas = state.auth?.barraca_id ? await listarFilaVendas(state.auth.barraca_id) : [];
    renderizarFilaSync();
    atualizarBarraStatus();
  });

  // OAuth 2.0 (PKCE) — botoes Google e GitHub (Issue #64)
  $("btn-oauth-google").addEventListener("click", () => iniciarLoginOAuth("google"));
  $("btn-oauth-github").addEventListener("click", () => iniciarLoginOAuth("github"));

  // PDV Tabs (Operacao vs Auditoria da Barraca)
  $("tab-pdv-operacao").addEventListener("click", () => {
    $("tab-pdv-operacao").classList.add("active");
    $("tab-pdv-auditoria").classList.remove("active");
    $("pdv-pane-operacao").classList.remove("hidden");
    $("pdv-pane-auditoria").classList.add("hidden");
  });

  $("tab-pdv-auditoria").addEventListener("click", () => {
    $("tab-pdv-auditoria").classList.add("active");
    $("tab-pdv-operacao").classList.remove("active");
    $("pdv-pane-auditoria").classList.remove("hidden");
    $("pdv-pane-operacao").classList.add("hidden");
    carregarAuditoria("pdv");
  });

  $("btn-audit-pdv-atualizar").addEventListener("click", () => carregarAuditoria("pdv"));
  $("btn-audit-pdv-filtrar").addEventListener("click", () => carregarAuditoria("pdv"));

  $("btn-abrir-modal-cota").addEventListener("click", abrirModalPuxarCota);
  $("btn-fechar-modal-cota").addEventListener("click", fecharModalCota);
  $("btn-cancelar-modal-cota").addEventListener("click", fecharModalCota);
  $("btn-confirmar-alocar-cota").addEventListener("click", confirmarAlocarCota);
  $("btn-devolver-cota").addEventListener("click", abrirModalDevolverCota);
  $("btn-fechar-modal-devolver-cota").addEventListener("click", fecharModalDevolverCota);
  $("btn-cancelar-modal-devolver-cota").addEventListener("click", fecharModalDevolverCota);
  $("btn-confirmar-devolver-cota").addEventListener("click", confirmarDevolverCota);
  $("btn-devolver-tudo-cota").addEventListener("click", confirmarDevolverTudoCota);

  // ADMIN Tabs (Barracas, Escrow Recovery, Auditoria Global)
  const alternarAbaAdmin = (aba) => {
    $("tab-admin-barracas").classList.toggle("active", aba === "barracas");
    $("tab-admin-escrow").classList.toggle("active", aba === "escrow");
    $("tab-admin-auditoria").classList.toggle("active", aba === "auditoria");
    $("admin-pane-barracas").classList.toggle("hidden", aba !== "barracas");
    $("admin-pane-escrow").classList.toggle("hidden", aba !== "escrow");
    $("admin-pane-auditoria").classList.toggle("hidden", aba !== "auditoria");
  };

  $("tab-admin-barracas").addEventListener("click", () => alternarAbaAdmin("barracas"));

  $("tab-admin-escrow").addEventListener("click", () => {
    alternarAbaAdmin("escrow");
    carregarCotasBarracaAdmin();
  });

  $("tab-admin-auditoria").addEventListener("click", () => {
    alternarAbaAdmin("auditoria");
    carregarAuditoria("admin");
  });

  $("btn-audit-admin-atualizar").addEventListener("click", () => carregarAuditoria("admin"));
  $("btn-audit-admin-filtrar").addEventListener("click", () => carregarAuditoria("admin"));

  $("btn-admin-recarregar-barracas").addEventListener("click", carregarBarracasAdmin);

  $("form-criar-barraca").addEventListener("submit", async (e) => {
    e.preventDefault();
    const senha = $("admin-nova-barraca-senha").value;
    if (senha.length < 8) {
      toast("A senha inicial da barraca deve ter pelo menos 8 caracteres.", "warning");
      return;
    }
    try {
      await api.adminCriarBarraca({
        nome: $("admin-nova-barraca-nome").value.trim(),
        login: $("admin-nova-barraca-login").value.trim(),
        senha,
      });
      $("form-criar-barraca").reset();
      await carregarBarracasAdmin();
      toast("Barraca criada com sucesso!", "success");
    } catch (err) {
      toast(`Erro ao criar barraca: ${err.message}`, "error");
    }
  });

  $("tabela-admin-barracas").addEventListener("click", async (e) => {
    const btnToggle = e.target.closest(".btn-toggle-barraca");
    if (btnToggle) {
      const novaAtiva = btnToggle.dataset.ativa !== "1";
      try {
        await api.adminAlterarStatusBarraca(btnToggle.dataset.id, novaAtiva);
        await carregarBarracasAdmin();
        toast("Status da barraca atualizado.", "success");
      } catch (err) {
        toast(`Erro ao alterar status: ${err.message}`, "error");
      }
      return;
    }

    const btnReset = e.target.closest(".btn-reset-senha");
    if (btnReset) {
      const novaSenha = window.prompt("Informe a nova senha compartilhada (mínimo 8 caracteres):");
      if (!novaSenha) return;
      if (novaSenha.length < 8) {
        toast("A nova senha deve ter pelo menos 8 caracteres.", "warning");
        return;
      }
      try {
        await api.adminResetarSenhaBarraca(btnReset.dataset.id, novaSenha);
        toast("Senha redefinida com sucesso!", "success");
      } catch (err) {
        toast(`Erro ao redefinir senha: ${err.message}`, "error");
      }
    }
  });

  $("btn-admin-buscar-cotas").addEventListener("click", carregarCotasBarracaAdmin);

  $("tabela-admin-cotas").addEventListener("click", async (e) => {
    const btnItem = e.target.closest(".btn-revogar-cota-item");
    if (btnItem) {
      const itemNome = btnItem.dataset.itemNome || btnItem.dataset.itemId;
      const qtd = Number(btnItem.dataset.qtd || 0);
      if (!qtd || !btnItem.dataset.itemId) return;
      if (
        !window.confirm(
          `Revogar ${qtd} un de "${itemNome}" do terminal ${btnItem.dataset.terminal} e devolver à barraca?`
        )
      ) {
        return;
      }
      try {
        await api.adminRevogarCotaTerminal(btnItem.dataset.barraca, btnItem.dataset.terminal, [
          { item_id: btnItem.dataset.itemId, quantidade: qtd },
        ]);
        await carregarCotasBarracaAdmin();
        toast(`Cota de "${itemNome}" (${qtd} un) revogada e devolvida à barraca!`, "success");
      } catch (err) {
        toast(`Erro ao revogar cota: ${err.message}`, "error");
      }
      return;
    }

    const btnTerminal = e.target.closest(".btn-revogar-cota-terminal");
    if (btnTerminal) {
      if (!window.confirm(`Revogar TODAS as cotas presas do terminal ${btnTerminal.dataset.terminal}?`)) return;
      try {
        await api.adminRevogarCotaTerminal(btnTerminal.dataset.barraca, btnTerminal.dataset.terminal, []);
        await carregarCotasBarracaAdmin();
        toast("Todas as cotas do terminal foram revogadas e devolvidas à barraca!", "success");
      } catch (err) {
        toast(`Erro ao revogar cotas do terminal: ${err.message}`, "error");
      }
    }
  });
}

/* --- OAuth 2.0 (PKCE S256) e Painel de Auditoria (Issue #64) --- */
async function iniciarLoginOAuth(provider) {
  if (isOffline()) {
    toast("O login OAuth 2.0 requer conexão com a internet.", "warning");
    return;
  }
  if (!state.modoDemoLocal) {
    await setApiBaseUrl($("input-api-url").value);
  }
  try {
    const codeVerifier = gerarCodeVerifier();
    const codeChallenge = await gerarCodeChallengeS256(codeVerifier);
    const redirectUri = obterRedirectUriAtual();

    const resp = await api.oauthIniciarLogin(provider, { codeChallenge, redirectUri });
    const data = resp.data || {};
    const authUrl = data.authorization_url || data.authorize_url || data.url;
    if (!authUrl) {
      throw new Error("Servidor não retornou authorization_url para iniciar o OAuth 2.0.");
    }

    // Protecao contra open redirect / esquemas inseguros (javascript:, data:, etc.)
    let parsedUrl;
    try {
      parsedUrl = new URL(authUrl, window.location.origin);
    } catch {
      throw new Error("URL de autorização OAuth inválida.");
    }
    const isLocalHttp =
      parsedUrl.protocol === "http:" &&
      (parsedUrl.hostname === "localhost" || parsedUrl.hostname === "127.0.0.1");
    if (parsedUrl.protocol !== "https:" && !isLocalHttp) {
      throw new Error(`Esquema não permitido na URL de autorização OAuth: ${parsedUrl.protocol}`);
    }

    if (!data.state || String(data.state).trim() === "") {
      throw new Error("Servidor não retornou parâmetro anti-CSRF (state) para iniciar o OAuth 2.0.");
    }

    salvarEstadoPkce({
      provider,
      codeVerifier,
      state: String(data.state),
      redirectUri,
    });

    window.location.assign(parsedUrl.toString());
  } catch (err) {
    limparEstadoPkce();
    toast(`Falha ao iniciar OAuth (${formatarProvedorOAuth(provider)}): ${err.message || err}`, "error");
  }
}

async function processarCallbackOAuthSePresente() {
  const params = new URLSearchParams(window.location.search);
  const oauthErro = params.get("error");
  const code = params.get("code");
  const returnedState = params.get("state");

  if (!oauthErro && !code) return false;

  // Limpa os parametros sensiveis da barra de endereco imediatamente
  window.history.replaceState({}, document.title, window.location.pathname);

  if (oauthErro) {
    limparEstadoPkce();
    const desc = params.get("error_description") || oauthErro;
    toast(`Autenticação OAuth cancelada ou recusada: ${desc}`, "error");
    return false;
  }

  const pkce = lerEstadoPkce();
  limparEstadoPkce();

  if (!pkce || !pkce.codeVerifier || !pkce.provider) {
    toast("Sessão PKCE expirada ou ausente. Tente entrar com OAuth novamente.", "warning");
    return false;
  }
  if (!pkce.state || !returnedState || pkce.state !== returnedState) {
    toast("Falha de validação anti-CSRF (state ausente ou divergente no callback OAuth).", "error");
    return false;
  }

  try {
    const resp = await api.oauthCallback(pkce.provider, {
      code,
      state: returnedState,
      codeVerifier: pkce.codeVerifier,
      redirectUri: pkce.redirectUri || obterRedirectUriAtual(),
    });
    const data = resp.data || {};
    const claims = decodificarClaimsJwt(data.access_token);

    configurarClienteApi({
      token: data.access_token,
      refreshToken: data.refresh_token || null,
      terminalId: state.terminalId,
      onTokenRefreshed,
      onAuthExpired: () => encerrarSessaoLocal({ motivo: "Sessão expirada. Faça login novamente." }),
    });

    const role = data.role || claims.role || "BARRACA";
    const barracaId = data.barraca_id ?? claims.barraca_id ?? null;
    let nomeBarraca = data.nome_barraca || data.barraca_nome || "";
    if (!nomeBarraca && role === "BARRACA") {
      try {
        const meResp = await api.getMe();
        nomeBarraca = meResp.data?.barraca_nome || meResp.data?.nome || "";
      } catch {
        nomeBarraca = "";
      }
    }

    const actorNome = data.actor_nome || data.nome || claims.nome || claims.name || data.actor_email || claims.email || "";
    const actorEmail = data.actor_email || data.email || claims.email || "";
    const oauthProvider = data.oauth_provider || claims.oauth_provider || pkce.provider;

    state.auth = {
      access_token: data.access_token,
      refresh_token: data.refresh_token || null,
      role,
      barraca_id: barracaId,
      nome_barraca: nomeBarraca || (role === "ADMIN" ? "Login Mestre (ADMIN)" : actorNome || "Barraca"),
      login: actorEmail || actorNome || role.toLowerCase(),
      actor_nome: actorNome,
      actor_email: actorEmail,
      oauth_provider: oauthProvider,
      auth_method: "oauth2",
    };

    await setSessaoValor("auth", state.auth);
    state.filaVendas = barracaId ? await listarFilaVendas(barracaId) : [];

    toast(
      `Autenticado via OAuth (${formatarProvedorOAuth(oauthProvider)}): ${actorNome || actorEmail}!`,
      "success"
    );
    return true;
  } catch (err) {
    toast(`Falha no callback OAuth 2.0: ${err.message || "Erro desconhecido"}`, "error");
    return false;
  }
}

function renderizarTabelaAuditoria(escopo, itens) {
  const tbody = $(escopo === "admin" ? "tabela-audit-admin" : "tabela-audit-pdv");
  if (!tbody) return;

  if (!itens.length) {
    tbody.innerHTML = `<tr><td colspan="7" style="color:var(--text-dim);">Nenhum evento de auditoria encontrado para os filtros informados.</td></tr>`;
    return;
  }

  tbody.innerHTML = itens
    .map((ev) => {
      const dataHora = ev.criado_em ? new Date(ev.criado_em).toLocaleString("pt-BR") : "—";
      const nome = ev.actor_nome || ev.usuario_nome || ev.actor_email || "Sistema";
      const email = ev.actor_email || ev.usuario_email || "";
      const isOAuth =
        ev.auth_method === "oauth2" ||
        (Boolean(ev.oauth_provider) && String(ev.oauth_provider).toLowerCase() !== "local");
      const provedorBadge = isOAuth
        ? `<span class="badge badge-oauth">OAuth: ${esc(formatarProvedorOAuth(ev.oauth_provider))}</span>`
        : `<span class="badge">Local</span>`;
      const barracaTxt = ev.barraca_id ? esc(String(ev.barraca_id).slice(0, 8)) + "…" : "Global";
      const terminalTxt = ev.terminal_id ? ` / TID ${esc(String(ev.terminal_id).slice(0, 8))}` : "";
      // Contrato Issue #62 usa `sucesso: boolean` (fallback para `status` textual)
      const statusOk =
        typeof ev.sucesso === "boolean"
          ? ev.sucesso
          : String(ev.status || "").toUpperCase() === "OK";
      const statusTexto =
        typeof ev.sucesso === "boolean"
          ? ev.sucesso
            ? "OK"
            : "FALHA"
          : String(ev.status || "FALHA");
      const statusBadge = statusOk
        ? `<span class="badge badge-online">OK</span>`
        : `<span class="badge badge-offline">${esc(statusTexto)}</span>`;
      const recursoTexto =
        ev.recurso ||
        (ev.recurso_tipo
          ? `${ev.recurso_tipo}${ev.recurso_id ? `:${ev.recurso_id}` : ""}`
          : ev.servico_origem || "—");
      const cid = ev.correlation_id
        ? `<span class="mono" title="${esc(ev.correlation_id)}">${esc(String(ev.correlation_id).slice(0, 13))}…</span>`
        : "—";

      return `
        <tr>
          <td>${esc(dataHora)}</td>
          <td>
            <strong>${esc(nome)}</strong>${email && email !== nome ? `<br /><span class="card-subtitle">${esc(email)}</span>` : ""}
            <div style="margin-top:4px;">${provedorBadge}</div>
          </td>
          <td><code>${esc(ev.acao || "—")}</code></td>
          <td class="mono">${barracaTxt}${terminalTxt}</td>
          <td>${esc(recursoTexto)}</td>
          <td>${statusBadge}</td>
          <td>${cid}</td>
        </tr>
      `;
    })
    .join("");
}

async function carregarAuditoria(escopo) {
  if (!state.auth) return;
  const tbody = $(escopo === "admin" ? "tabela-audit-admin" : "tabela-audit-pdv");
  if (isOffline()) {
    if (tbody) {
      tbody.innerHTML = `<tr><td colspan="7" style="color:var(--text-dim);">Dispositivo em Modo Offline — reconecte para consultar a trilha de auditoria.</td></tr>`;
    }
    toast("Modo Offline ativo: auditoria requer conexão com o servidor.", "warning");
    return;
  }

  const prefixo = escopo === "admin" ? "audit-admin" : "audit-pdv";
  const correlationIdFiltro = ($(`${prefixo}-filtro-cid`)?.value || "").trim();
  const uuidRegex = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
  if (correlationIdFiltro && !state.modoDemoLocal && !uuidRegex.test(correlationIdFiltro)) {
    toast("Informe o UUID completo para filtrar por X-Correlation-ID.", "warning");
    return;
  }

  const filtros = {
    actor_email: $(`${prefixo}-filtro-email`)?.value || "",
    acao: $(`${prefixo}-filtro-acao`)?.value || "",
    correlation_id: correlationIdFiltro,
    limit: 50,
  };

  try {
    const resp = await api.listarAuditoria(filtros);
    const dados = resp.data;
    const itens = Array.isArray(dados) ? dados : Array.isArray(dados?.itens) ? dados.itens : Array.isArray(dados?.items) ? dados.items : [];
    if (escopo === "admin") {
      state.auditoriaAdmin = itens;
    } else {
      state.auditoriaPdv = itens;
    }
    renderizarTabelaAuditoria(escopo, itens);
  } catch (err) {
    if (tbody) {
      tbody.innerHTML = `<tr><td colspan="7" style="color:var(--text-dim);">Erro ao consultar auditoria: ${esc(err.message || "Falha de rede")}</td></tr>`;
    }
    toast(`Erro ao carregar auditoria: ${err.message || "Erro desconhecido"}`, "error");
  }
}

async function inicializar() {
  registrarServiceWorker();
  state.terminalId = await obterOuCriarTerminalId();
  state.modoOfflineForcado = Boolean(await getSessaoValor("modo_offline_forcado", false));
  state.modoDemoLocal = Boolean(await getSessaoValor("modo_demo_local", false));
  state.auth = await getSessaoValor("auth", null);
  state.catalogo = await listarCatalogoCotas();
  state.filaVendas = state.auth?.barraca_id ? await listarFilaVendas(state.auth.barraca_id) : [];

  $("input-api-url").value = await getApiBaseUrl();
  $("chk-modo-demo").checked = state.modoDemoLocal;

  configurarClienteApi({
    modoOfflineForcado: state.modoOfflineForcado,
    modoDemoLocal: state.modoDemoLocal,
    token: state.auth?.access_token || null,
    refreshToken: state.auth?.refresh_token || null,
    terminalId: state.terminalId,
    onTokenRefreshed,
    onAuthExpired: () => encerrarSessaoLocal({ motivo: "Sessão expirada. Faça login novamente." }),
  });

  bindEventos();

  // Processa callback OAuth 2.0 (?code=...&state=...) antes de renderizar
  await processarCallbackOAuthSePresente();

  renderizarTelas();

  if (state.auth && !isOffline()) {
    if (state.auth.role === "ADMIN") {
      carregarBarracasAdmin();
    } else {
      sincronizarCatalogoECotasOnline().catch(() => {});
    }
  }
}

inicializar();
