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
  adminLojas: [],
  adminCotas: [],
  lojaBarracas: [],
  lojaBarracaSelecionada: null, // { id, nome }
  auditoriaPdv: [],
  auditoriaAdmin: [],
  auditoriaLoja: [],
  sincronizando: false,
  syncReexecutar: false,
  pendentesDispositivo: 0,
  modoFilaAsync: false,
  enviandoAsync: false,
  sseStreamsAtivos: new Set(),
  vendasAsyncRecentes: [],
  volumeAsyncSessao: 0,
  pedidosAsyncConfirmadosSessao: 0,
  pedidosAsyncContabilizados: new Set(),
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

function atualizarKpisPdv() {
  const totalCota = state.catalogo.reduce((acc, i) => acc + Number(i.cota_local_disponivel || 0), 0);
  const totalCentral = state.catalogo.reduce((acc, i) => acc + Number(i.saldo_geral_conhecido || 0), 0);
  const denom = totalCota + totalCentral;
  const pct = denom > 0 ? Math.round((totalCota / denom) * 100) : 0;

  const pendentes = state.filaVendas.filter((v) => v.status === "PENDENTE_SYNC" || v.status === "ERRO").length;
  const erros = state.filaVendas.filter((v) => v.status === "ERRO").length;
  const volumeOffline = state.filaVendas.reduce((acc, v) => acc + Number(v.total || 0), 0);
  const volume = volumeOffline + Number(state.volumeAsyncSessao || 0);
  const totalPedidosSessao = state.filaVendas.length + Number(state.pedidosAsyncConfirmadosSessao || 0);
  const offline = isOffline();

  const elCota = $("kpi-cota-total");
  const elCotaPct = $("kpi-cota-pct");
  const elFila = $("kpi-fila-pendentes");
  const elFilaNota = $("kpi-fila-nota");
  const elVol = $("kpi-volume-sessao");
  const elPed = $("kpi-pedidos-count");

  if (elCota) elCota.textContent = `${totalCota} un`;
  if (elCotaPct) {
    elCotaPct.textContent = offline
      ? totalCota > 0
        ? "Pronto p/ venda"
        : "Sem cota local"
      : `${pct}% do saldo`;
  }
  if (elFila) elFila.textContent = `${pendentes} ${pendentes === 1 ? "pendente" : "pendentes"}`;
  if (elFilaNota) {
    if (erros > 0) elFilaNota.textContent = `${erros} erro p/ reenvio`;
    else if (pendentes > 0) elFilaNota.textContent = offline ? "Aguardando rede" : "Pronto p/ sync";
    else elFilaNota.textContent = "Tudo sincronizado";
  }
  if (elVol) elVol.textContent = moeda(volume);
  if (elPed) elPed.textContent = `${totalPedidosSessao} ${totalPedidosSessao === 1 ? "pedido" : "pedidos"}`;
}

async function atualizarPendentesLogin() {
  try {
    const pendentes = await listarVendasPendentes();
    state.pendentesDispositivo = pendentes.length;
  } catch {
    state.pendentesDispositivo = 0;
  }
  const loginFila = $("login-badge-fila-sync");
  if (loginFila && !state.auth) {
    const n = state.pendentesDispositivo;
    loginFila.textContent = `Fila: ${n} ${n === 1 ? "pendente" : "pendentes"}`;
  }
}

function atualizarBarraStatus({ reRenderPdv = false } = {}) {
  const offline = isOffline();
  document.body.classList.toggle("is-offline", offline);
  const metaTheme = $("meta-theme-color");
  if (metaTheme) metaTheme.setAttribute("content", offline ? "#071A22" : "#0B2A36");

  const badge = $("badge-conectividade");
  const connTag = $("sb-conn-tag");
  const btnOffline = $("btn-toggle-offline");
  const loginBadge = $("login-badge-conectividade");
  const loginBtnOffline = $("login-btn-toggle-offline");
  const avisoPdv = $("aviso-offline-pdv");

  if (badge) {
    badge.className = offline ? "conn-status is-off" : "conn-status";
    badge.innerHTML = `<span class="status-led"></span>${offline ? "OFFLINE" : "Online"}`;
  }
  if (connTag) connTag.textContent = offline ? "ESCROW" : "IndexedDB";

  const labelToggle = state.modoOfflineForcado ? "Voltar para Online" : "Forçar Modo Offline";
  if (btnOffline) btnOffline.textContent = labelToggle;

  if (loginBadge) {
    loginBadge.className = offline ? "live-pill is-off" : "live-pill";
    loginBadge.innerHTML = `<span class="live-dot"></span>${offline ? "OFFLINE" : "ONLINE"}`;
  }
  if (loginBtnOffline) {
    const spanLbl = loginBtnOffline.querySelector(".btn-offline-label");
    if (spanLbl) spanLbl.textContent = state.modoOfflineForcado ? "Voltar Online" : "Forçar Offline";
  }

  if (avisoPdv) avisoPdv.classList.toggle("hidden", !offline);
  const avisoAuditPdv = $("aviso-offline-audit-pdv");
  const avisoAuditAdmin = $("aviso-offline-audit-admin");
  const avisoAuditLoja = $("aviso-offline-audit-loja");
  if (avisoAuditPdv) avisoAuditPdv.classList.toggle("hidden", !offline);
  if (avisoAuditAdmin) avisoAuditAdmin.classList.toggle("hidden", !offline);
  if (avisoAuditLoja) avisoAuditLoja.classList.toggle("hidden", !offline);

  const chkAsync = $("chk-modo-fila-async");
  const asyncHint = $("async-mode-hint");
  if (chkAsync) chkAsync.disabled = offline;
  if (asyncHint) {
    asyncHint.textContent = offline
      ? "Offline ativo: vendas usam Escrow local no IndexedDB"
      : state.modoFilaAsync
        ? "Ativo: POST /pedidos/async (202) · usa Saldo Central + SSE"
        : "Online: POST /pedidos/async (202) sobre Saldo Central + SSE";
  }

  const pendentes = state.filaVendas.filter((v) => v.status === "PENDENTE_SYNC" || v.status === "ERRO").length;
  const textoFila = `${pendentes} ${pendentes === 1 ? "venda na fila" : "vendas na fila"}`;
  const badgeFila = $("badge-fila-sync");
  if (badgeFila) badgeFila.textContent = textoFila;
  const pendentesLogin = state.auth ? pendentes : state.pendentesDispositivo;
  const loginFila = $("login-badge-fila-sync");
  if (loginFila) loginFila.textContent = `Fila: ${pendentesLogin} ${pendentesLogin === 1 ? "pendente" : "pendentes"}`;

  const curto = state.terminalId ? state.terminalId.slice(0, 8) : "--------";
  const elTidCurto = $("badge-terminal-curto");
  if (elTidCurto) elTidCurto.textContent = `TID ${curto}`;
  const elLoginTid = $("login-terminal-id");
  if (elLoginTid) elLoginTid.textContent = state.terminalId || "--------";

  const btnCatalogo = $("btn-atualizar-catalogo");
  const btnCota = $("btn-abrir-modal-cota");
  const btnDevolver = $("btn-devolver-cota");
  const btnSync = $("btn-sincronizar-agora");
  const btnSyncLbl = $("btn-sync-label");
  if (btnCatalogo) btnCatalogo.disabled = offline;
  if (btnCota) btnCota.disabled = offline;
  if (btnDevolver) btnDevolver.disabled = offline;
  if (btnSync) btnSync.disabled = offline || pendentes === 0 || state.sincronizando;
  if (btnSyncLbl) btnSyncLbl.textContent = pendentes > 0 ? `Sincronizar (${pendentes})` : "Sincronizar";

  const pillModo = $("pill-fila-modo");
  if (pillModo) pillModo.textContent = offline ? "Modo Local Ativo" : "IndexedDB";

  // Bloco Ambiente & Sync da Sidebar
  const totalCota = state.catalogo.reduce((acc, i) => acc + Number(i.cota_local_disponivel || 0), 0);
  const elEnvBack = $("env-backend-label");
  const elEnvSync = $("env-ultimo-sync");
  const elEnvEscrow = $("env-escrow-status");
  if (elEnvBack) {
    elEnvBack.textContent = offline ? "Desconectado" : state.modoDemoLocal ? "Demo Local" : "API Real";
    elEnvBack.className = offline ? "env-v warn" : "env-v";
  }
  if (elEnvSync) {
    let melhorTs = 0;
    for (const v of state.filaVendas) {
      if (v.status === "SINCRONIZADO" || v.status === "SINCRONIZADO_ANTERIORMENTE") {
        const raw = v.sincronizado_em || v.criado_em_offline;
        const ts = raw ? Date.parse(raw) : 0;
        if (Number.isFinite(ts) && ts > melhorTs) melhorTs = ts;
      }
    }
    elEnvSync.textContent = melhorTs > 0 ? new Date(melhorTs).toLocaleTimeString("pt-BR") : "—";
  }
  if (elEnvEscrow) {
    elEnvEscrow.textContent = offline ? `Ativo (${totalCota} un)` : "Íntegro";
    elEnvEscrow.className = offline ? "env-v warn" : "env-v ok";
  }

  document.querySelectorAll(".btn-retry-sync").forEach((btn) => {
    btn.disabled = offline || state.sincronizando;
  });

  if (state.auth?.role === "BARRACA") {
    atualizarKpisPdv();
    if (reRenderPdv) {
      renderizarCatalogo();
      renderizarCarrinho();
      renderizarVendasAsync();
      renderizarFilaSync();
    }
  }
}

function iniciaisOperador(nome, role) {
  if (role === "ADMIN") return "AD";
  if (role === "LOJA") return "LJ";
  const texto = String(nome || "OP").trim();
  const matchBarraca = texto.match(/barraca\s*0?(\d+)/i);
  if (matchBarraca) return `B${matchBarraca[1]}`;
  const partes = texto.split(/\s+/).filter(Boolean);
  if (partes.length >= 2) return (partes[0][0] + partes[1][0]).toUpperCase();
  return texto.slice(0, 2).toUpperCase() || "OP";
}

function renderizarTelas() {
  const telaLogin = $("tela-login");
  const appShell = $("app-shell");
  const telaPdv = $("tela-pdv");
  const telaAdmin = $("tela-admin");
  const telaLoja = $("tela-loja");
  const navPdv = $("nav-pdv");
  const navAdmin = $("nav-admin");
  const navLoja = $("nav-loja");
  const badgeUser = $("badge-usuario");
  const opAuthSub = $("op-auth-sub");
  const opAvatar = $("op-avatar");
  const btnSair = $("btn-sair");

  telaLogin.classList.add("hidden");
  appShell.classList.add("hidden");
  telaPdv.classList.add("hidden");
  telaAdmin.classList.add("hidden");
  if (telaLoja) telaLoja.classList.add("hidden");
  navPdv.classList.add("hidden");
  navAdmin.classList.add("hidden");
  if (navLoja) navLoja.classList.add("hidden");

  if (!state.auth) {
    telaLogin.classList.remove("hidden");
    badgeUser.classList.add("hidden");
    btnSair.classList.add("hidden");
    const demoChips = $("demo-quick-chips");
    if (demoChips) demoChips.classList.toggle("hidden", !state.modoDemoLocal);
    atualizarBarraStatus();
    return;
  }

  appShell.classList.remove("hidden");
  btnSair.classList.remove("hidden");
  badgeUser.classList.remove("hidden");

  const isAdmin = state.auth.role === "ADMIN";
  const isLoja = state.auth.role === "LOJA";
  const nomePrincipal = isAdmin
    ? "ADMIN"
    : isLoja
      ? state.auth.nome_loja || state.auth.login || "Minha Loja"
      : state.auth.nome_barraca || state.auth.login || "Barraca";

  if (opAvatar) opAvatar.textContent = iniciaisOperador(nomePrincipal, state.auth.role);

  if (state.auth.auth_method === "oauth2") {
    const provedor = formatarProvedorOAuth(state.auth.oauth_provider);
    const ator = state.auth.actor_nome || state.auth.actor_email || state.auth.login || "Operador";
    badgeUser.textContent = nomePrincipal;
    badgeUser.title = `${state.auth.actor_email || ator} | Método: OAuth 2.0 (${provedor}) | Perfil: ${state.auth.role}`;
    if (opAuthSub) opAuthSub.textContent = `${ator} · OAuth ${provedor}`;
  } else {
    badgeUser.textContent = nomePrincipal;
    badgeUser.title = `Perfil: ${state.auth.role} | Login local`;
    if (opAuthSub) {
      opAuthSub.textContent = isAdmin
        ? "Login Mestre"
        : isLoja
          ? `Gestor Loja: ${state.auth.login || "local"}`
          : `Operador: ${state.auth.login || "local"}`;
    }
  }

  const ocultarPdvMeta = isAdmin || isLoja;
  const sbEnv = document.querySelector(".sb-env-wrap");
  const badgeFila = $("badge-fila-sync");
  if (sbEnv) sbEnv.classList.toggle("hidden", ocultarPdvMeta);
  if (badgeFila) badgeFila.classList.toggle("hidden", ocultarPdvMeta);

  if (isAdmin) {
    navAdmin.classList.remove("hidden");
    telaAdmin.classList.remove("hidden");
    atualizarBarraStatus();
  } else if (isLoja) {
    if (navLoja) navLoja.classList.remove("hidden");
    if (telaLoja) telaLoja.classList.remove("hidden");
    const elLojaTitulo = $("loja-titulo");
    if (elLojaTitulo) elLojaTitulo.textContent = `Minhas Barracas — ${nomePrincipal}`;
    atualizarBarraStatus();
  } else {
    navPdv.classList.remove("hidden");
    telaPdv.classList.remove("hidden");
    $("pdv-titulo-barraca").textContent = `PDV — ${state.auth.nome_barraca || "Barraca"}`;
    atualizarBarraStatus({ reRenderPdv: true });
  }
}

function iconeProdutoSvg(nome) {
  const n = String(nome || "").toLowerCase();
  if (/suco|agua|água|refri|bebida|caf[eé]|cerveja|ch[aá]|milk|shake|coco/.test(n)) {
    return {
      cls: "fresh",
      svg: `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M17 8h1a4 4 0 1 1 0 8h-1"></path><path d="M3 8h14v9a4 4 0 0 1-4 4H7a4 4 0 0 1-4-4Z"></path><line x1="6" y1="2" x2="6" y2="4"></line><line x1="10" y1="2" x2="10" y2="4"></line><line x1="14" y1="2" x2="14" y2="4"></line></svg>`,
    };
  }
  if (/cachorro|hot|lanche|pastel|hamb|churras|espeto|pizza|bolo|salgado|pipoca|milho|tapioca|a[cç]a[ií]/.test(n)) {
    return {
      cls: "warm",
      svg: `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M8.5 14.5A2.5 2.5 0 0 0 11 12c0-1.38-.5-2-1-3-1.072-2.143-.224-4.054 2-6 .5 2.5 2 4.9 4 6.5 2 1.6 3 3.5 3 5.5a7 7 0 1 1-14 0c0-1.153.433-2.294 1-3a2.5 2.5 0 0 0 2.5 2.5z"></path></svg>`,
    };
  }
  return {
    cls: "neutral",
    svg: `<svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M21 16V8a2 2 0 0 0-1-1.73l-7-4a2 2 0 0 0-2 0l-7 4A2 2 0 0 0 3 8v8a2 2 0 0 0 1 1.73l7 4a2 2 0 0 0 2 0l7-4A2 2 0 0 0 21 16z"></path><polyline points="3.27 6.96 12 12.01 20.73 6.96"></polyline><line x1="12" y1="22.08" x2="12" y2="12"></line></svg>`,
  };
}

function isModoFilaAsyncAtivo() {
  return Boolean(state.modoFilaAsync && !isOffline());
}

function reconciliarCarrinhoComModoAtual() {
  if (!state.carrinho.size) return;
  const asyncAtivo = isModoFilaAsyncAtivo();
  let ajustados = 0;

  for (const [itemId, entry] of Array.from(state.carrinho.entries())) {
    const item = state.catalogo.find((i) => i.item_id === itemId);
    const limite = item
      ? asyncAtivo
        ? Number(item.saldo_geral_conhecido ?? 0)
        : Number(item.cota_local_disponivel || 0)
      : 0;
    if (limite <= 0) {
      state.carrinho.delete(itemId);
      ajustados += 1;
    } else if (entry.quantidade > limite) {
      entry.quantidade = limite;
      ajustados += 1;
    }
  }

  if (ajustados > 0) {
    toast(
      asyncAtivo
        ? "Comanda ajustada ao saldo central disponível para o modo fila SQS."
        : "Comanda ajustada à cota local Escrow disponível.",
      "info"
    );
  }
}

function renderizarCatalogo() {
  const container = $("pdv-catalogo");
  const resumoEl = $("pdv-catalogo-resumo");
  const offline = isOffline();
  const asyncAtivo = isModoFilaAsyncAtivo();

  if (!state.catalogo.length) {
    if (resumoEl) resumoEl.textContent = "0 produtos cadastrados";
    container.innerHTML = `<div class="alert">Nenhum item carregado. Clique em <strong>Atualizar</strong> e depois em <strong>Puxar Cota</strong>.</div>`;
    return;
  }

  const totalLocal = state.catalogo.reduce((acc, i) => acc + Number(i.cota_local_disponivel || 0), 0);
  const totalCentral = state.catalogo.reduce((acc, i) => acc + Number(i.saldo_geral_conhecido ?? 0), 0);
  if (resumoEl) {
    resumoEl.textContent = offline
      ? `Operação local ativa · ${totalLocal} un em cota`
      : asyncAtivo
        ? `Modo Fila SQS ativo · ${totalCentral} un no saldo central`
        : `${state.catalogo.length} produtos cadastrados · toque para lançar`;
  }

  container.innerHTML = state.catalogo
    .map((item) => {
      const noCarrinho = state.carrinho.get(item.item_id)?.quantidade || 0;
      const cotaBase = Number(item.cota_local_disponivel || 0);
      const saldoCentralBase = Number(item.saldo_geral_conhecido ?? 0);
      const cotaRestante = asyncAtivo ? cotaBase : Math.max(0, cotaBase - noCarrinho);
      const saldoCentral = asyncAtivo ? Math.max(0, saldoCentralBase - noCarrinho) : saldoCentralBase;
      const disponivelNoModo = asyncAtivo ? saldoCentral : cotaRestante;
      const totalRef = cotaRestante + saldoCentral;
      const pctBar = totalRef > 0 ? Math.min(100, Math.round((disponivelNoModo / totalRef) * 100)) : 0;
      const classeZero = disponivelNoModo <= 0 ? "sem-cota" : "";
      const classeValorCota = cotaRestante > 0 ? "ok" : "zero";
      const classeValorCentral = asyncAtivo ? (saldoCentral > 0 ? "ok" : "zero") : "central";
      const icone = iconeProdutoSvg(item.nome);

      let acaoHtml = "";
      if (asyncAtivo) {
        if (saldoCentral > 0) {
          acaoHtml = `
            <button type="button" class="btn-card-add btn-add-item" data-item-id="${esc(item.item_id)}">
              <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                <line x1="12" y1="5" x2="12" y2="19"></line>
                <line x1="5" y1="12" x2="19" y2="12"></line>
              </svg>
              Adicionar (Fila SQS)
            </button>`;
        } else {
          acaoHtml = `
            <button type="button" class="btn-off-locked" disabled>
              <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
                <rect x="3" y="11" width="18" height="11" rx="2" ry="2"></rect>
                <path d="M7 11V7a5 5 0 0 1 10 0v4"></path>
              </svg>
              ${cotaRestante > 0 ? "Sem saldo central (use cota Escrow)" : "Sem saldo central disponível"}
            </button>`;
        }
      } else if (cotaRestante > 0) {
        acaoHtml = `
          <button type="button" class="btn-card-add btn-add-item" data-item-id="${esc(item.item_id)}">
            <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <line x1="12" y1="5" x2="12" y2="19"></line>
              <line x1="5" y1="12" x2="19" y2="12"></line>
            </svg>
            Adicionar à comanda
          </button>`;
      } else if (!offline && saldoCentral > 0) {
        acaoHtml = `
          <button type="button" class="btn-pull-item" data-item-id="${esc(item.item_id)}">
            <svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <path d="M21 15v4a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2v-4"></path>
              <polyline points="7 10 12 15 17 10"></polyline>
              <line x1="12" y1="15" x2="12" y2="3"></line>
            </svg>
            Puxar cota (${saldoCentral} disp.)
          </button>`;
      } else {
        acaoHtml = `
          <button type="button" class="btn-off-locked" disabled>
            <svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <rect x="3" y="11" width="18" height="11" rx="2" ry="2"></rect>
              <path d="M7 11V7a5 5 0 0 1 10 0v4"></path>
            </svg>
            ${offline ? "Sem cota local (offline)" : "Sem estoque disponível"}
          </button>`;
      }

      return `
        <article class="product-card ${classeZero}">
          <div class="prod-top">
            <div class="prod-id">
              <div class="prod-emblem ${icone.cls}">${icone.svg}</div>
              <div>
                <h4 class="prod-name">${esc(item.nome)}</h4>
                <p class="prod-desc">${esc(item.descricao || "Produto da barraca")}</p>
              </div>
            </div>
            <span class="prod-price ${disponivelNoModo <= 0 ? "muted" : ""} mono">${moeda(item.preco)}</span>
          </div>
          <div class="quota-box">
            <div class="quota-cols">
              <div>
                <span class="q-lbl">Cota Local</span>
                <span class="q-val ${classeValorCota} num">${cotaRestante} un</span>
              </div>
              <div>
                <span class="q-lbl">Saldo Central</span>
                <span class="q-val ${classeValorCentral} num">${saldoCentral} un</span>
              </div>
            </div>
            <div class="q-track"><div class="q-fill" style="width:${pctBar}%;"></div></div>
          </div>
          ${acaoHtml}
        </article>
      `;
    })
    .join("");
}

function renderizarCarrinho() {
  const lista = $("pdv-carrinho");
  const totalEl = $("pdv-total-carrinho");
  const totalLbl = $("pdv-total-label");
  const comandaBadge = $("pdv-comanda-badge");
  const quotaImpact = $("pdv-quota-impact");
  const btnConfirmar = $("btn-confirmar-venda");
  const btnConfirmarLbl = $("btn-confirmar-venda-label");
  const offline = isOffline();
  const asyncAtivo = isModoFilaAsyncAtivo();

  const numComanda = String(state.filaVendas.length + 1).padStart(2, "0");
  if (comandaBadge) {
    comandaBadge.textContent = offline
      ? `Offline · #${numComanda}`
      : asyncAtivo
        ? `Fila SQS · #${numComanda}`
        : `Comanda #${numComanda}`;
  }
  if (btnConfirmarLbl) {
    btnConfirmarLbl.textContent = offline
      ? "Confirmar Venda Offline"
      : asyncAtivo
        ? "Enfileirar Venda (202 Async)"
        : "Confirmar Venda";
  }

  const itens = Array.from(state.carrinho.values());
  if (!itens.length) {
    lista.innerHTML = `
      <div class="cart-empty">
        <svg width="26" height="26" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
          <path d="M6 2L3 6v14a2 2 0 0 0 2 2h14a2 2 0 0 0 2-2V6l-3-4z"></path>
          <line x1="3" y1="6" x2="21" y2="6"></line>
          <path d="M16 10a4 4 0 0 1-8 0"></path>
        </svg>
        <div class="cart-empty-title">Nenhum item selecionado</div>
        <div class="cart-empty-sub">Toque em um produto ao lado para iniciar a venda.</div>
      </div>`;
    totalEl.textContent = moeda(0);
    if (totalLbl) totalLbl.textContent = "Total (0 itens)";
    if (quotaImpact) {
      quotaImpact.innerHTML = `<span>${
        offline
          ? "Salva localmente no IndexedDB"
          : asyncAtivo
            ? "Envia para fila SQS (abate saldo central)"
            : "Abate da cota local"
      }</span><span>0 un</span>`;
    }
    btnConfirmar.disabled = true;
    return;
  }

  let total = 0;
  let totalUnidades = 0;
  lista.innerHTML = itens
    .map((it) => {
      const sub = Number(it.preco) * Number(it.quantidade);
      total += sub;
      totalUnidades += Number(it.quantidade);
      return `
        <div class="cart-item">
          <div>
            <div class="cart-name">${esc(it.nome)}</div>
            <div class="cart-unit mono">${moeda(it.preco)} / un</div>
          </div>
          <div class="cart-controls">
            <div class="stepper">
              <button type="button" class="step-btn btn-rem-item" data-item-id="${esc(it.item_id)}" aria-label="Remover 1">−</button>
              <span class="step-num num">${it.quantidade}</span>
              <button type="button" class="step-btn btn-inc-item" data-item-id="${esc(it.item_id)}" aria-label="Adicionar 1">+</button>
            </div>
            <span class="cart-sub mono">${moeda(sub)}</span>
          </div>
        </div>
      `;
    })
    .join("");

  totalEl.textContent = moeda(total);
  if (totalLbl) totalLbl.textContent = `Total (${totalUnidades} ${totalUnidades === 1 ? "item" : "itens"})`;
  if (quotaImpact) {
    if (asyncAtivo) {
      const totalCentralDisp = state.catalogo.reduce((acc, i) => acc + Number(i.saldo_geral_conhecido ?? 0), 0);
      const restanteCentral = Math.max(0, totalCentralDisp - totalUnidades);
      quotaImpact.innerHTML = `<span>Abate ${totalUnidades} un do saldo central (SQS)</span><span>Restarão ${restanteCentral} un</span>`;
    } else {
      const totalCotaDisp = state.catalogo.reduce((acc, i) => acc + Number(i.cota_local_disponivel || 0), 0);
      const restante = Math.max(0, totalCotaDisp - totalUnidades);
      quotaImpact.innerHTML = `<span>${offline ? "Salva localmente no IndexedDB" : `Abate ${totalUnidades} un da cota local`}</span><span>Restarão ${restante} un</span>`;
    }
  }
  btnConfirmar.disabled = Boolean(state.enviandoAsync);
}

function renderStatusPill(variante, texto) {
  return `<span class="status-pill ${variante}"><span class="status-dot"></span>${esc(texto)}</span>`;
}

function badgeStatusVenda(status) {
  if (status === "SINCRONIZADO" || status === "SINCRONIZADO_ANTERIORMENTE") {
    return renderStatusPill("status-ok", status);
  }
  if (status === "ERRO") {
    return renderStatusPill("status-err", "ERRO");
  }
  return renderStatusPill("status-pend", "PENDENTE LOCAL");
}

function renderizarFilaSync() {
  const tbody = $("tabela-fila-sync");
  const footer = $("fila-sync-footer");
  const offline = isOffline();

  if (!state.filaVendas.length) {
    tbody.innerHTML = `<tr><td colspan="7" style="text-align:center; color:var(--text-dim);">Nenhuma venda registrada neste aparelho ainda.</td></tr>`;
    if (footer) {
      footer.innerHTML = `<span>0 pedidos no IndexedDB</span><span class="mono">${offline ? "Escrow local protegido" : "Idempotência UUIDv4 ativa"}</span>`;
    }
    return;
  }

  let syncCount = 0;
  let errCount = 0;
  let pendCount = 0;

  tbody.innerHTML = state.filaVendas
    .map((v) => {
      if (v.status === "SINCRONIZADO" || v.status === "SINCRONIZADO_ANTERIORMENTE") syncCount += 1;
      else if (v.status === "ERRO") errCount += 1;
      else pendCount += 1;

      const hora = new Date(v.criado_em_offline).toLocaleTimeString("pt-BR");
      const resumoItens = (v.itens || []).map((i) => `${i.quantidade}× ${esc(i.nome || i.item_id.slice(0, 6))}`).join(", ");
      const cid = v.correlation_id
        ? `<span class="td-cid mono">${esc(v.correlation_id)}</span>`
        : `<span class="td-cid mono">aguardando sincronização…</span>`;

      let acaoCell = `<span class="td-done">Concluído</span>`;
      if (v.status === "ERRO") {
        acaoCell = `
          <button type="button" class="btn-retry-sync" ${offline || state.sincronizando ? "disabled" : ""}>
            <svg width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
              <polyline points="23 4 23 10 17 10"></polyline>
              <path d="M20.49 15a9 9 0 1 1-2.12-9.36L23 10"></path>
            </svg>
            Reenviar
          </button>`;
      } else if (v.status !== "SINCRONIZADO" && v.status !== "SINCRONIZADO_ANTERIORMENTE") {
        acaoCell = `<span class="td-done">${offline ? "Na fila" : "Pendente"}</span>`;
      }

      return `
        <tr>
          <td class="td-muted mono">${esc(hora)}</td>
          <td class="td-muted mono" title="${esc(v.pedido_id)}">${esc(v.pedido_id.slice(0, 13))}…</td>
          <td style="font-weight:500;">${resumoItens}</td>
          <td class="td-total mono">${moeda(v.total)}</td>
          <td>${badgeStatusVenda(v.status)}</td>
          <td>${cid}</td>
          <td style="text-align:right;">${acaoCell}</td>
        </tr>
      `;
    })
    .join("");

  if (footer) {
    const totalPed = state.filaVendas.length;
    const partes = [`${totalPed} ${totalPed === 1 ? "pedido" : "pedidos"} no IndexedDB`];
    if (syncCount) partes.push(`${syncCount} sincronizado${syncCount > 1 ? "s" : ""}`);
    if (pendCount) partes.push(`${pendCount} pendente${pendCount > 1 ? "s" : ""}`);
    if (errCount) partes.push(`${errCount} com erro`);
    footer.innerHTML = `<span>${partes.join(" · ")}</span><span class="mono">${offline ? "Escrow local protegido" : "Idempotência UUIDv4 ativa"}</span>`;
  }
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
  atualizarKpisPdv();
  renderizarCatalogo();
  renderizarCarrinho();
}

function badgeStatusAsync(status) {
  const st = String(status || "ENFILEIRADO").toUpperCase();
  if (st === "CONFIRMADO") return renderStatusPill("status-ok", "CONFIRMADO");
  if (st === "FALHOU" || st === "CANCELADO") return renderStatusPill("status-err", st);
  return renderStatusPill("status-pend", st);
}

function renderizarVendasAsync() {
  const card = $("card-vendas-async");
  const tbody = $("tabela-vendas-async");
  const footer = $("vendas-async-footer");
  if (!card || !tbody) return;

  const exibir = Boolean(state.modoFilaAsync || state.vendasAsyncRecentes.length > 0);
  card.classList.toggle("hidden", !exibir);
  if (!exibir) return;

  if (!state.vendasAsyncRecentes.length) {
    tbody.innerHTML = `<tr><td colspan="6" style="text-align:center; color:var(--text-dim);">Nenhuma venda enviada pela fila SQS nesta sessão ainda.</td></tr>`;
    if (footer) {
      footer.innerHTML = `<span>0 vendas online na sessão</span><span class="mono">SQS + SSE em tempo real</span>`;
    }
    return;
  }

  let okCount = 0;
  let pendCount = 0;
  let errCount = 0;

  tbody.innerHTML = state.vendasAsyncRecentes
    .map((v) => {
      const st = String(v.status || "ENFILEIRADO").toUpperCase();
      if (st === "CONFIRMADO") okCount += 1;
      else if (st === "FALHOU" || st === "CANCELADO") errCount += 1;
      else pendCount += 1;

      const hora = new Date(v.criado_em).toLocaleTimeString("pt-BR");
      const resumoItens = (v.itens || []).map((i) => `${i.quantidade}× ${esc(i.nome || String(i.item_id || "").slice(0, 6))}`).join(", ");
      const origem = esc(String(v.origem || "SQS").toUpperCase());
      const cidCurto = v.correlation_id ? esc(String(v.correlation_id).slice(0, 13)) + "…" : "aguardando…";
      const detalheExtra = v.detalhe ? `<div style="font-size:11px; color:var(--text-dim); margin-top:2px;">${esc(v.detalhe)}</div>` : "";

      return `
        <tr>
          <td class="td-muted mono">${esc(hora)}</td>
          <td class="td-muted mono" title="${esc(v.pedido_id)}">${esc(String(v.pedido_id || "").slice(0, 13))}…</td>
          <td style="font-weight:500;">${resumoItens}</td>
          <td class="td-total mono">${moeda(v.total)}</td>
          <td>${badgeStatusAsync(st)}</td>
          <td>
            <span class="td-cid mono" title="${esc(v.correlation_id || "")}">${origem} · ${cidCurto}</span>
            ${detalheExtra}
          </td>
        </tr>
      `;
    })
    .join("");

  if (footer) {
    const total = state.vendasAsyncRecentes.length;
    const partes = [`${total} ${total === 1 ? "venda online" : "vendas online"} na sessão`];
    if (okCount) partes.push(`${okCount} confirmada${okCount > 1 ? "s" : ""}`);
    if (pendCount) partes.push(`${pendCount} em fila`);
    if (errCount) partes.push(`${errCount} falha${errCount > 1 ? "s" : ""}`);
    footer.innerHTML = `<span>${partes.join(" · ")}</span><span class="mono">SQS + SSE · Saldo Central</span>`;
  }
}

function registrarOuAtualizarVendaAsync(registro, { criarSeAusente = true } = {}) {
  if (!registro?.pedido_id) return;
  const idx = state.vendasAsyncRecentes.findIndex((v) => v.pedido_id === registro.pedido_id);
  if (idx >= 0) {
    state.vendasAsyncRecentes[idx] = { ...state.vendasAsyncRecentes[idx], ...registro };
  } else if (criarSeAusente) {
    state.vendasAsyncRecentes.unshift({
      criado_em: new Date().toISOString(),
      ...registro,
    });
    if (state.vendasAsyncRecentes.length > 50) {
      state.vendasAsyncRecentes.length = 50;
    }
  } else {
    return;
  }
  renderizarVendasAsync();
}

function contabilizarVendaAsyncConfirmada(pedidoId, total) {
  if (!pedidoId || state.pedidosAsyncContabilizados.has(pedidoId)) return;
  state.pedidosAsyncContabilizados.add(pedidoId);
  state.pedidosAsyncConfirmadosSessao += 1;
  state.volumeAsyncSessao += Number(total || 0);
  atualizarKpisPdv();
}

function atualizarPainelPedidoAsync({ status, pedidoId, correlationId, origem = "SSE", detalhe = "" }) {
  const painel = $("painel-pedido-async");
  const elStatus = $("async-pedido-status");
  const elCanal = $("async-pedido-canal");
  const elDetalhe = $("async-pedido-detalhe");
  if (!painel) return;
  painel.classList.remove("hidden");
  if (elStatus) elStatus.textContent = status;
  if (elCanal) elCanal.textContent = String(origem || "SSE").toUpperCase();
  if (elDetalhe) {
    const pid = pedidoId ? `ID ${String(pedidoId).slice(0, 8)}…` : "";
    const cid = correlationId ? ` · CID ${String(correlationId).slice(0, 8)}…` : "";
    const extra = detalhe ? ` · ${detalhe}` : "";
    elDetalhe.textContent = `${pid}${cid}${extra}`;
  }
}

async function confirmarVendaAssincrona(itens) {
  if (state.enviandoAsync) return;
  state.enviandoAsync = true;
  const btnConfirmar = $("btn-confirmar-venda");
  if (btnConfirmar) btnConfirmar.disabled = true;

  const itensSnapshot = itens.map((i) => ({
    item_id: i.item_id,
    nome: i.nome,
    preco: Number(i.preco_unitario),
    quantidade: Number(i.quantidade),
  }));
  const itensPayload = itens.map((i) => ({
    item_id: i.item_id,
    quantidade: i.quantidade,
    preco_unitario: i.preco_unitario.toFixed(2),
  }));

  try {
    const resp = await api.criarPedidoAsync(itensPayload);
    const dados = resp.data || {};
    const pedidoId = dados.pedido_id;
    const cid = dados.correlation_id || resp.correlationId;

    const totalEstimado = itensSnapshot.reduce((acc, it) => acc + Number(it.preco) * Number(it.quantidade), 0);

    state.carrinho.clear();
    renderizarCatalogo();
    renderizarCarrinho();

    registrarOuAtualizarVendaAsync({
      pedido_id: pedidoId,
      itens: itensSnapshot,
      total: totalEstimado,
      status: "ENFILEIRADO",
      origem: "SQS",
      correlation_id: cid,
      detalhe: "202 Accepted — aguardando réplica…",
    });

    atualizarPainelPedidoAsync({
      status: "ENFILEIRADO (202 Accepted)",
      pedidoId,
      correlationId: cid,
      origem: "SQS",
      detalhe: "Aguardando réplica consumidora…",
    });
    toast(`Pedido enfileirado (202 Accepted) — ID ${String(pedidoId || "").slice(0, 8)}`, "info");

    if (!pedidoId) return;

    const fecharStream = await api.abrirStreamPedidoEventos(pedidoId, {
      onStatus: (ev) => {
        registrarOuAtualizarVendaAsync(
          {
            pedido_id: pedidoId,
            status: String(ev.status || "ENFILEIRADO").toUpperCase(),
            origem: ev.origem || "SSE",
            correlation_id: ev.correlation_id || cid,
            detalhe: "Processando na fila SQS…",
          },
          { criarSeAusente: false }
        );
        atualizarPainelPedidoAsync({
          status: `${ev.status || "ENFILEIRADO"} (202 Accepted)`,
          pedidoId,
          correlationId: ev.correlation_id || cid,
          origem: ev.origem || "SSE",
          detalhe: "Processando na fila SQS…",
        });
      },
      onTerminal: async (ev) => {
        state.sseStreamsAtivos.delete(fecharStream);
        const st = String(ev.status || "CONFIRMADO").toUpperCase();
        const valorFinal = ev.total != null ? Number(ev.total) : totalEstimado;
        registrarOuAtualizarVendaAsync(
          {
            pedido_id: pedidoId,
            status: st,
            total: valorFinal,
            origem: ev.origem || "SSE",
            correlation_id: ev.correlation_id || cid,
            detalhe: ev.erro ? ev.erro : "Processado pela réplica",
          },
          { criarSeAusente: false }
        );
        if (st === "CONFIRMADO") {
          contabilizarVendaAsyncConfirmada(pedidoId, valorFinal);
        }
        atualizarPainelPedidoAsync({
          status: st,
          pedidoId,
          correlationId: ev.correlation_id || cid,
          origem: ev.origem || "SSE",
          detalhe: ev.erro ? ev.erro : ev.total ? `Total ${moeda(ev.total)}` : "Processado pela réplica",
        });
        if (st === "CONFIRMADO") {
          toast(`Pedido ${String(pedidoId).slice(0, 8)} CONFIRMADO via ${String(ev.origem || "SSE").toUpperCase()}!`, "success");
          await sincronizarCatalogoECotasOnline().catch(() => {});
        } else {
          await sincronizarCatalogoECotasOnline().catch(() => {});
          if (state.carrinho.size === 0) {
            for (const snap of itensSnapshot) {
              state.carrinho.set(snap.item_id, { ...snap });
            }
            reconciliarCarrinhoComModoAtual();
            renderizarCatalogo();
            renderizarCarrinho();
          }
          toast(
            `Pedido ${String(pedidoId).slice(0, 8)} terminou com status ${st}${ev.erro ? `: ${ev.erro}` : ""}. Comanda restaurada para revisão.`,
            "error"
          );
        }
      },
      onErro: (msg) => {
        state.sseStreamsAtivos.delete(fecharStream);
        registrarOuAtualizarVendaAsync(
          {
            pedido_id: pedidoId,
            status: "AGUARDANDO",
            origem: "POLLING",
            correlation_id: cid,
            detalhe: msg,
          },
          { criarSeAusente: false }
        );
        atualizarPainelPedidoAsync({
          status: "AGUARDANDO CONFIRMAÇÃO",
          pedidoId,
          correlationId: cid,
          origem: "POLLING",
          detalhe: msg,
        });
        toast(msg, "warning");
      },
    });
    state.sseStreamsAtivos.add(fecharStream);
  } catch (err) {
    toast(`Falha ao enfileirar pedido assíncrono: ${err.message || "Erro desconhecido"}`, "error");
  } finally {
    state.enviandoAsync = false;
    renderizarCarrinho();
  }
}

async function confirmarVendaLocal() {
  if (!state.auth || !state.carrinho.size) return;
  const itens = Array.from(state.carrinho.values()).map((i) => ({
    item_id: i.item_id,
    nome: i.nome,
    quantidade: Number(i.quantidade),
    preco_unitario: Number(i.preco),
  }));

  if (state.modoFilaAsync && !isOffline()) {
    await confirmarVendaAssincrona(itens);
    return;
  }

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
      sincronizarFilaAgora({ silencioso: true }).catch(() => {});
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

  state.sincronizando = true;
  state.syncReexecutar = false;
  let syncConcluidoSemErro = false;

  try {
    const pendentes = await listarVendasPendentes(state.auth.barraca_id);
    if (!pendentes.length) {
      if (!silencioso) toast("Não há vendas pendentes para sincronizar.", "info");
      return;
    }

    atualizarBarraStatus();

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
      sincronizarFilaAgora({ silencioso: true }).catch(() => {});
    } else {
      state.syncReexecutar = false;
    }
  }
}

function abrirModalPuxarCota(focusItemId = null) {
  const alvoId = typeof focusItemId === "string" ? focusItemId : null;
  if (!state.catalogo.length) {
    toast("Atualize o catálogo antes de puxar cotas.", "warning");
    return;
  }
  const lista = $("modal-cota-lista");
  lista.innerHTML = state.catalogo
    .map((item) => {
      const focado = alvoId && item.item_id === alvoId;
      const defaultVal = alvoId
        ? focado && item.saldo_geral_conhecido > 0
          ? Math.min(10, item.saldo_geral_conhecido)
          : 0
        : item.saldo_geral_conhecido > 0
          ? Math.min(5, item.saldo_geral_conhecido)
          : 0;
      return `
      <div class="quota-alloc-row ${focado ? "is-focused" : ""}">
        <div>
          <strong>${esc(item.nome)}</strong><br />
          <span class="card-subtitle">Disponível na barraca: ${item.saldo_geral_conhecido} un | Cota atual: ${item.cota_local_disponivel} un</span>
        </div>
        <input class="input input-alloc-qtd" type="number" min="0" max="${Number(item.saldo_geral_conhecido)}" value="${defaultVal}" data-item-id="${esc(item.item_id)}" />
      </div>
    `;
    })
    .join("");
  $("modal-cota").classList.remove("hidden");
  if (alvoId) {
    const inp = lista.querySelector(`.input-alloc-qtd[data-item-id="${CSS.escape(alvoId)}"]`);
    if (inp) {
      inp.focus();
      inp.select();
    }
  }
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
  for (const fechar of Array.from(state.sseStreamsAtivos)) {
    try {
      fechar();
    } catch {
      // ignore
    }
  }
  state.sseStreamsAtivos.clear();
  const painelAsync = $("painel-pedido-async");
  if (painelAsync) painelAsync.classList.add("hidden");
  const cardVendasAsync = $("card-vendas-async");
  if (cardVendasAsync) cardVendasAsync.classList.add("hidden");
  const painelLojaDetalhe = $("loja-painel-barraca");
  if (painelLojaDetalhe) painelLojaDetalhe.classList.add("hidden");

  state.auth = null;
  state.catalogo = [];
  state.filaVendas = [];
  state.vendasAsyncRecentes = [];
  state.volumeAsyncSessao = 0;
  state.pedidosAsyncConfirmadosSessao = 0;
  state.pedidosAsyncContabilizados.clear();
  state.lojaBarracas = [];
  state.lojaBarracaSelecionada = null;
  state.auditoriaPdv = [];
  state.auditoriaAdmin = [];
  state.auditoriaLoja = [];
  state.syncReexecutar = false;
  state.carrinho.clear();
  const tbPdv = $("tabela-audit-pdv");
  const tbAdmin = $("tabela-audit-admin");
  const tbLoja = $("tabela-audit-loja");
  if (tbPdv) tbPdv.innerHTML = "";
  if (tbAdmin) tbAdmin.innerHTML = "";
  if (tbLoja) tbLoja.innerHTML = "";
  configurarClienteApi({ token: null, refreshToken: null });
  await atualizarPendentesLogin();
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
    tbody.innerHTML = `<tr><td colspan="6" style="text-align:center;">Nenhuma barraca cadastrada.</td></tr>`;
    return;
  }
  const lojasPorId = new Map(state.adminLojas.map((l) => [String(l.id), l]));
  tbody.innerHTML = state.adminBarracas
    .map((b) => {
      const loja = b.loja_id ? lojasPorId.get(String(b.loja_id)) : null;
      const lojaHtml = loja
        ? `<strong>${esc(loja.nome)}</strong><br /><span class="mono" style="font-size:0.75rem; color:var(--text-dim);">${esc(loja.slug || "")}${loja.ativa ? "" : " · Inativa"}</span>`
        : b.loja_id
          ? `<span class="mono" style="font-size:0.78rem; color:var(--text-dim);">${esc(String(b.loja_id).slice(0, 8))}…</span>`
          : `<span style="color:var(--text-dim);">—</span>`;
      return `
      <tr>
        <td><strong>${esc(b.nome)}</strong></td>
        <td>${lojaHtml}</td>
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
    `;
    })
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
                class="btn btn-danger-soft btn-sm btn-revogar-cota-item"
                data-barraca="${esc(barracaId)}"
                data-terminal="${esc(c.terminal_id)}"
                data-item-id="${esc(c.item_id)}"
                data-item-nome="${esc(c.item_nome || c.item_id)}"
                data-qtd="${Number(c.quantidade_alocada)}"
              >
                Revogar Item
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
async function alternarModoOffline() {
  state.modoOfflineForcado = !state.modoOfflineForcado;
  await setSessaoValor("modo_offline_forcado", state.modoOfflineForcado);
  configurarClienteApi({ modoOfflineForcado: state.modoOfflineForcado });
  reconciliarCarrinhoComModoAtual();
  atualizarBarraStatus({ reRenderPdv: true });
  if (!isOffline() && state.auth?.role === "BARRACA") {
    sincronizarFilaAgora({ silencioso: true });
  }
}

function adicionarUnidadeCarrinho(itemId) {
  const item = state.catalogo.find((i) => i.item_id === itemId);
  if (!item) return;

  const atual = state.carrinho.get(itemId);
  const qtdAtual = atual ? atual.quantidade : 0;
  if (isModoFilaAsyncAtivo()) {
    if (qtdAtual >= Number(item.saldo_geral_conhecido ?? 0)) {
      toast("Limite do saldo central disponível atingido para este item.", "warning");
      return;
    }
  } else if (qtdAtual >= Number(item.cota_local_disponivel || 0)) {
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
}

function bindEventos() {
  $("btn-toggle-offline").addEventListener("click", alternarModoOffline);
  const loginToggleOffline = $("login-btn-toggle-offline");
  if (loginToggleOffline) loginToggleOffline.addEventListener("click", alternarModoOffline);

  window.addEventListener("online", () => {
    atualizarBarraStatus({ reRenderPdv: true });
    toast("Conexão restaurada! Verificando fila de sincronização...", "info");
    if (state.auth?.role === "BARRACA" && !state.modoOfflineForcado) {
      sincronizarFilaAgora({ silencioso: true });
    }
  });

  window.addEventListener("offline", () => {
    reconciliarCarrinhoComModoAtual();
    atualizarBarraStatus({ reRenderPdv: true });
    toast("Sem internet — operando em Modo Offline com cota local.", "warning");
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
      statusEl.textContent = `/health OK (HTTP ${resp.status})`;
    } catch (err) {
      statusEl.textContent = `Falha: ${err.message}`;
    }
  });

  $("chk-modo-demo").addEventListener("change", async (e) => {
    state.modoDemoLocal = e.target.checked;
    configurarClienteApi({ modoDemoLocal: state.modoDemoLocal });
    await setSessaoValor("modo_demo_local", state.modoDemoLocal);
    const demoChips = $("demo-quick-chips");
    if (demoChips) demoChips.classList.toggle("hidden", !state.modoDemoLocal);
  });

  const demoChipsContainer = $("demo-quick-chips");
  if (demoChipsContainer) {
    demoChipsContainer.addEventListener("click", async (e) => {
      const chip = e.target.closest("[data-demo-login]");
      if (!chip) return;
      $("login-usuario").value = chip.dataset.demoLogin || "";
      $("login-senha").value = chip.dataset.demoPass || "";
      demoChipsContainer.querySelectorAll(".q-chip").forEach((c) => c.classList.remove("active"));
      chip.classList.add("active");
      if (!$("chk-modo-demo").checked) {
        $("chk-modo-demo").checked = true;
        state.modoDemoLocal = true;
        configurarClienteApi({ modoDemoLocal: true });
        await setSessaoValor("modo_demo_local", true);
      }
    });
  }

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
      let nomeLoja = data.nome_loja || "";
      if ((!nomeBarraca && data.role === "BARRACA") || (!nomeLoja && data.role === "LOJA")) {
        try {
          const meResp = await api.getMe();
          if (data.role === "BARRACA") {
            nomeBarraca = meResp.data?.barraca_nome || meResp.data?.nome || login;
          } else if (data.role === "LOJA") {
            nomeLoja = meResp.data?.nome_loja || meResp.data?.nome || login;
          }
        } catch {
          if (data.role === "BARRACA") nomeBarraca = login;
          if (data.role === "LOJA") nomeLoja = login;
        }
      }

      state.auth = {
        access_token: data.access_token,
        refresh_token: data.refresh_token || null,
        role: data.role,
        barraca_id: data.barraca_id || null,
        loja_id: data.loja_id || null,
        nome_loja: nomeLoja || (data.role === "LOJA" ? login : null),
        nome_barraca: nomeBarraca || (data.role === "ADMIN" ? "Login Mestre (ADMIN)" : login),
        login,
        actor_nome: data.actor_nome || data.nome || nomeLoja || nomeBarraca || login,
        actor_email: data.actor_email || data.email || null,
        oauth_provider: data.oauth_provider || null,
        auth_method: data.auth_method || "password",
      };
      await setSessaoValor("auth", state.auth);

      if (state.auth.role === "ADMIN") {
        state.filaVendas = [];
        await Promise.all([carregarBarracasAdmin(), carregarLojasAdmin()]);
      } else if (state.auth.role === "LOJA") {
        state.filaVendas = [];
        await carregarBarracasLoja();
      } else {
        state.filaVendas = await listarFilaVendas(state.auth.barraca_id);
        await sincronizarCatalogoECotasOnline();
      }
      renderizarTelas();
      const saudacao =
        state.auth.role === "LOJA"
          ? state.auth.nome_loja || login
          : state.auth.nome_barraca || login;
      toast(`Bem-vindo(a), ${saudacao}!`, "success");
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
    const btnPull = e.target.closest(".btn-pull-item");
    if (btnPull) {
      abrirModalPuxarCota(btnPull.dataset.itemId);
      return;
    }
    const btn = e.target.closest(".btn-add-item");
    if (!btn) return;
    adicionarUnidadeCarrinho(btn.dataset.itemId);
  });

  $("pdv-carrinho").addEventListener("click", (e) => {
    const btnInc = e.target.closest(".btn-inc-item");
    if (btnInc) {
      adicionarUnidadeCarrinho(btnInc.dataset.itemId);
      return;
    }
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

  $("tabela-fila-sync").addEventListener("click", (e) => {
    const btnRetry = e.target.closest(".btn-retry-sync");
    if (!btnRetry || btnRetry.disabled) return;
    sincronizarFilaAgora({ silencioso: false });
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

  $("btn-abrir-modal-cota").addEventListener("click", () => abrirModalPuxarCota());
  $("btn-fechar-modal-cota").addEventListener("click", fecharModalCota);
  $("btn-cancelar-modal-cota").addEventListener("click", fecharModalCota);
  $("btn-confirmar-alocar-cota").addEventListener("click", confirmarAlocarCota);
  $("btn-devolver-cota").addEventListener("click", abrirModalDevolverCota);
  $("btn-fechar-modal-devolver-cota").addEventListener("click", fecharModalDevolverCota);
  $("btn-cancelar-modal-devolver-cota").addEventListener("click", fecharModalDevolverCota);
  $("btn-confirmar-devolver-cota").addEventListener("click", confirmarDevolverCota);
  $("btn-devolver-tudo-cota").addEventListener("click", confirmarDevolverTudoCota);

  // ADMIN Tabs (Lojas, Barracas, Escrow Recovery, Auditoria Global)
  const alternarAbaAdmin = (aba) => {
    $("tab-admin-lojas")?.classList.toggle("active", aba === "lojas");
    $("tab-admin-barracas").classList.toggle("active", aba === "barracas");
    $("tab-admin-escrow").classList.toggle("active", aba === "escrow");
    $("tab-admin-auditoria").classList.toggle("active", aba === "auditoria");
    $("admin-pane-lojas")?.classList.toggle("hidden", aba !== "lojas");
    $("admin-pane-barracas").classList.toggle("hidden", aba !== "barracas");
    $("admin-pane-escrow").classList.toggle("hidden", aba !== "escrow");
    $("admin-pane-auditoria").classList.toggle("hidden", aba !== "auditoria");
  };

  $("tab-admin-lojas")?.addEventListener("click", () => {
    alternarAbaAdmin("lojas");
    carregarLojasAdmin();
  });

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

  $("btn-admin-recarregar-lojas")?.addEventListener("click", carregarLojasAdmin);

  const inputLojaNome = $("admin-nova-loja-nome");
  const inputLojaSlug = $("admin-nova-loja-slug");
  if (inputLojaNome && inputLojaSlug) {
    inputLojaSlug.addEventListener("input", () => {
      inputLojaSlug.dataset.manual = inputLojaSlug.value.trim() ? "1" : "";
    });
    inputLojaNome.addEventListener("input", () => {
      if (inputLojaSlug.dataset.manual === "1") return;
      const slugAuto = inputLojaNome.value
        .normalize("NFD")
        .replace(/[\u0300-\u036f]/g, "")
        .toLowerCase()
        .replace(/[^a-z0-9]+/g, "-")
        .replace(/^-+|-+$/g, "")
        .slice(0, 80);
      inputLojaSlug.value = slugAuto;
    });
  }

  $("form-criar-loja")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const nome = $("admin-nova-loja-nome").value.trim();
    const slug = $("admin-nova-loja-slug").value.trim().toLowerCase();
    if (nome.length < 3 || slug.length < 3) {
      toast("Informe nome e slug válidos (mínimo 3 caracteres).", "warning");
      return;
    }
    try {
      await api.adminCriarLoja({ nome, slug, ativa: true });
      $("form-criar-loja").reset();
      if (inputLojaSlug) inputLojaSlug.dataset.manual = "";
      await carregarLojasAdmin();
      toast(`Loja "${nome}" criada com sucesso!`, "success");
    } catch (err) {
      toast(`Erro ao criar loja: ${err.message}`, "error");
    }
  });

  $("tabela-admin-lojas")?.addEventListener("click", async (e) => {
    const btnToggle = e.target.closest(".btn-toggle-loja");
    if (!btnToggle) return;
    const novaAtiva = btnToggle.dataset.ativa !== "1";
    const nomeLoja = btnToggle.dataset.nome || "esta loja";
    if (!novaAtiva && !window.confirm(`Desativar "${nomeLoja}"? Todas as sessões ativas de barracas desta loja serão revogadas.`)) {
      return;
    }
    try {
      await api.adminAtualizarLoja(btnToggle.dataset.id, { ativa: novaAtiva });
      await carregarLojasAdmin();
      toast(novaAtiva ? `Loja "${nomeLoja}" reativada.` : `Loja "${nomeLoja}" desativada e sessões revogadas.`, "success");
    } catch (err) {
      toast(`Erro ao atualizar loja: ${err.message}`, "error");
    }
  });

  $("btn-admin-recarregar-barracas").addEventListener("click", carregarBarracasAdmin);

  $("form-criar-barraca").addEventListener("submit", async (e) => {
    e.preventDefault();
    const senha = $("admin-nova-barraca-senha").value;
    if (senha.length < 8) {
      toast("A senha inicial da barraca deve ter pelo menos 8 caracteres.", "warning");
      return;
    }
    try {
      const lojaId = ($("admin-nova-barraca-loja")?.value || "").trim();
      const payload = {
        nome: $("admin-nova-barraca-nome").value.trim(),
        login: $("admin-nova-barraca-login").value.trim(),
        senha,
      };
      if (lojaId) payload.loja_id = lojaId;
      await api.adminCriarBarraca(payload);
      $("form-criar-barraca").reset();
      await Promise.all([carregarBarracasAdmin(), carregarLojasAdmin()]);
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

  // Toggle Modo Fila Assíncrona (SQS + SSE — Issue #97)
  const chkAsync = $("chk-modo-fila-async");
  if (chkAsync) {
    chkAsync.addEventListener("change", async (e) => {
      state.modoFilaAsync = Boolean(e.target.checked);
      await setSessaoValor("modo_fila_async", state.modoFilaAsync);
      reconciliarCarrinhoComModoAtual();
      atualizarBarraStatus({ reRenderPdv: true });
      toast(
        state.modoFilaAsync
          ? "Modo Fila Assíncrona (202 Accepted + SSE) ativado — vendas debitam o saldo central."
          : "Modo padrão (Escrow / Sync automático) restaurado.",
        "info"
      );
    });
  }

  const btnLimparAsync = $("btn-limpar-vendas-async");
  if (btnLimparAsync) {
    btnLimparAsync.addEventListener("click", () => {
      state.vendasAsyncRecentes = [];
      renderizarVendasAsync();
      toast("Lista de vendas online limpa (KPIs da sessão preservados).", "info");
    });
  }

  // Navegação e ações do Perfil LOJA (Issue #97)
  const alternarAbaLoja = (aba) => {
    const tabB = $("tab-loja-barracas");
    const tabA = $("tab-loja-auditoria");
    const paneB = $("loja-pane-barracas");
    const paneA = $("loja-pane-auditoria");
    if (tabB) tabB.classList.toggle("active", aba === "barracas");
    if (tabA) tabA.classList.toggle("active", aba === "auditoria");
    if (paneB) paneB.classList.toggle("hidden", aba !== "barracas");
    if (paneA) paneA.classList.toggle("hidden", aba !== "auditoria");
  };

  $("tab-loja-barracas")?.addEventListener("click", () => {
    alternarAbaLoja("barracas");
    carregarBarracasLoja();
  });

  $("tab-loja-auditoria")?.addEventListener("click", () => {
    alternarAbaLoja("auditoria");
    carregarAuditoria("loja");
  });

  $("btn-loja-recarregar-barracas")?.addEventListener("click", carregarBarracasLoja);
  $("btn-audit-loja-atualizar")?.addEventListener("click", () => carregarAuditoria("loja"));
  $("btn-audit-loja-filtrar")?.addEventListener("click", () => carregarAuditoria("loja"));

  $("form-loja-criar-barraca")?.addEventListener("submit", async (e) => {
    e.preventDefault();
    const nome = $("loja-nova-barraca-nome").value.trim();
    const login = $("loja-nova-barraca-login").value.trim();
    const senha = $("loja-nova-barraca-senha").value;
    try {
      await api.lojaCriarBarraca({ nome, login, senha });
      $("form-loja-criar-barraca").reset();
      await carregarBarracasLoja();
      toast(`Barraca "${nome}" criada na sua loja!`, "success");
    } catch (err) {
      toast(`Erro ao criar barraca: ${err.message}`, "error");
    }
  });

  $("tabela-loja-barracas")?.addEventListener("click", async (e) => {
    const btnDetalhe = e.target.closest(".btn-loja-ver-detalhe");
    if (btnDetalhe) {
      await abrirDetalheBarracaLoja(btnDetalhe.dataset.id, btnDetalhe.dataset.nome || "Barraca");
      return;
    }
    const btnToggle = e.target.closest(".btn-loja-toggle-barraca");
    if (!btnToggle) return;
    const novaAtiva = btnToggle.dataset.ativa !== "1";
    try {
      await api.lojaAtualizarBarraca(btnToggle.dataset.id, { ativa: novaAtiva });
      await carregarBarracasLoja();
      toast("Status da barraca atualizado na loja.", "success");
    } catch (err) {
      toast(`Erro ao atualizar barraca: ${err.message}`, "error");
    }
  });

  $("btn-loja-detalhe-atualizar")?.addEventListener("click", () => {
    if (state.lojaBarracaSelecionada) {
      abrirDetalheBarracaLoja(state.lojaBarracaSelecionada.id, state.lojaBarracaSelecionada.nome);
    }
  });

  $("btn-loja-detalhe-fechar")?.addEventListener("click", () => {
    state.lojaBarracaSelecionada = null;
    $("loja-painel-barraca")?.classList.add("hidden");
  });
}

/* --- Funcoes ADMIN Lojas (Hierarquia 3 Níveis) --- */
async function carregarLojasAdmin() {
  try {
    const resp = await api.adminListarLojas();
    state.adminLojas = Array.isArray(resp.data) ? resp.data : [];
    renderizarAdminLojas();
  } catch (err) {
    toast(`Erro ao carregar lojas: ${err.message}`, "error");
  }
}

function renderizarAdminLojas() {
  const selectLoja = $("admin-nova-barraca-loja");
  if (selectLoja) {
    const selecionada = selectLoja.value;
    selectLoja.innerHTML =
      `<option value="">Loja padrão</option>` +
      state.adminLojas
        .map(
          (l) =>
            `<option value="${esc(l.id)}">${esc(l.nome)} (${esc(l.slug || "—")})${l.ativa ? "" : " [Inativa]"}</option>`
        )
        .join("");
    if (selecionada && state.adminLojas.some((l) => String(l.id) === String(selecionada))) {
      selectLoja.value = selecionada;
    }
  }

  const tbody = $("tabela-admin-lojas");
  if (!tbody) return;
  if (!state.adminLojas.length) {
    tbody.innerHTML = `<tr><td colspan="6" style="color:var(--text-dim);">Nenhuma loja cadastrada.</td></tr>`;
    return;
  }
  tbody.innerHTML = state.adminLojas
    .map(
      (l) => `
      <tr>
        <td><strong>${esc(l.nome)}</strong></td>
        <td class="mono">${esc(l.slug || "—")}</td>
        <td class="num">${Number(l.total_barracas ?? 0)}</td>
        <td class="mono" style="font-size:0.78rem; color:var(--text-dim);">${esc(l.id)}</td>
        <td>
          <span class="badge ${l.ativa ? "badge-online" : "badge-offline"}">
            ${l.ativa ? "Ativa" : "Inativa"}
          </span>
        </td>
        <td>
          <button type="button" class="btn btn-outline btn-toggle-loja" data-id="${esc(l.id)}" data-ativa="${l.ativa ? "1" : "0"}" data-nome="${esc(l.nome)}">
            ${l.ativa ? "Desativar" : "Ativar"}
          </button>
        </td>
      </tr>
    `
    )
    .join("");

  if (state.adminBarracas.length) {
    renderizarBarracasAdmin();
  }
}

/* --- Funcoes LOJA (Hierarquia 3 Níveis — Issue #97) --- */
async function carregarBarracasLoja() {
  try {
    const resp = await api.lojaListarBarracas();
    state.lojaBarracas = Array.isArray(resp.data) ? resp.data : [];
    renderizarBarracasLoja();
  } catch (err) {
    toast(`Falha ao listar barracas da loja: ${err.message}`, "error");
  }
}

function renderizarBarracasLoja() {
  const tbody = $("tabela-loja-barracas");
  if (!tbody) return;
  if (!state.lojaBarracas.length) {
    tbody.innerHTML = `<tr><td colspan="5" style="text-align:center;">Nenhuma barraca cadastrada nesta loja.</td></tr>`;
    return;
  }
  tbody.innerHTML = state.lojaBarracas
    .map(
      (b) => `
      <tr>
        <td><strong>${esc(b.nome)}</strong></td>
        <td class="mono">${esc(b.login || "-")}</td>
        <td class="mono">${esc(String(b.id).slice(0, 8))}…</td>
        <td>${b.ativa ? '<span class="st-badge ok"><span class="st-dot"></span>Ativa</span>' : '<span class="st-badge err"><span class="st-dot"></span>Inativa</span>'}</td>
        <td class="row-inline">
          <button type="button" class="btn btn-anchor btn-sm btn-loja-ver-detalhe" data-id="${esc(b.id)}" data-nome="${esc(b.nome)}">
            Produtos &amp; Vendas
          </button>
          <button type="button" class="btn btn-outline btn-sm btn-loja-toggle-barraca" data-id="${esc(b.id)}" data-ativa="${b.ativa ? "1" : "0"}">
            ${b.ativa ? "Desativar" : "Reativar"}
          </button>
        </td>
      </tr>
    `
    )
    .join("");
}

async function carregarTodosPedidosBarraca(barracaId, { maxPaginas = 10, tamanhoPagina = 100 } = {}) {
  const todos = [];
  let totalApi = 0;
  for (let pagina = 0; pagina < maxPaginas; pagina += 1) {
    const offset = pagina * tamanhoPagina;
    const resp = await api.listarPedidos({ barracaId, limit: tamanhoPagina, offset });
    const lote = Array.isArray(resp.data?.items) ? resp.data.items : [];
    totalApi = Number(resp.data?.total ?? todos.length + lote.length);
    todos.push(...lote);
    if (lote.length < tamanhoPagina || todos.length >= totalApi) {
      break;
    }
  }
  return { pedidos: todos, totalApi, truncado: totalApi > todos.length };
}

function limparDetalheBarracaLojaParaCarregamento() {
  const zeros = [
    ["loja-kpi-faturamento", "…"],
    ["loja-kpi-pedidos", "…"],
    ["loja-kpi-unidades", "Carregando…"],
    ["loja-kpi-ticket", "…"],
    ["loja-kpi-estoque", "…"],
    ["loja-kpi-reservado", "…"],
  ];
  for (const [id, txt] of zeros) {
    const el = $(id);
    if (el) el.textContent = txt;
  }
  const graficoEl = $("loja-grafico-vendas");
  if (graficoEl) {
    graficoEl.innerHTML = `<div style="color:var(--text-dim); font-size:0.9rem; padding:10px 0;">Carregando produtos e histórico de vendas…</div>`;
  }
  const tbody = $("tabela-loja-detalhe-produtos");
  if (tbody) {
    tbody.innerHTML = `<tr><td colspan="6" style="text-align:center; color:var(--text-dim);">Carregando catálogo e faturamento…</td></tr>`;
  }
}

async function abrirDetalheBarracaLoja(barracaId, barracaNome) {
  if (!barracaId) return;
  if (isOffline()) {
    toast("Modo Offline ativo: consulta de produtos e faturamento requer conexão.", "warning");
    return;
  }
  state.lojaBarracaSelecionada = { id: barracaId, nome: barracaNome };
  const painel = $("loja-painel-barraca");
  const titulo = $("loja-detalhe-titulo");
  if (painel) painel.classList.remove("hidden");
  if (titulo) titulo.textContent = `Produtos & Faturamento — ${barracaNome}`;
  limparDetalheBarracaLojaParaCarregamento();

  try {
    const [prodResp, pedInfo] = await Promise.all([
      api.listarProdutos(barracaId),
      carregarTodosPedidosBarraca(barracaId),
    ]);
    // Descarta resposta antiga caso o operador tenha trocado de barraca ou fechado o painel
    if (state.lojaBarracaSelecionada?.id !== barracaId) return;
    const produtos = Array.isArray(prodResp.data) ? prodResp.data : [];
    renderizarDetalheBarracaLoja(produtos, pedInfo.pedidos, {
      totalApi: pedInfo.totalApi,
      truncado: pedInfo.truncado,
    });
    painel?.scrollIntoView({ behavior: "smooth", block: "start" });
  } catch (err) {
    if (state.lojaBarracaSelecionada?.id !== barracaId) return;
    const graficoEl = $("loja-grafico-vendas");
    if (graficoEl) {
      graficoEl.innerHTML = `<div style="color:var(--danger, #c0392b); font-size:0.9rem; padding:10px 0;">Falha ao carregar dados: ${esc(err.message || "Erro de rede")}</div>`;
    }
    const tbody = $("tabela-loja-detalhe-produtos");
    if (tbody) {
      tbody.innerHTML = `<tr><td colspan="6" style="text-align:center; color:var(--text-dim);">Não foi possível carregar os dados desta barraca.</td></tr>`;
    }
    toast(`Erro ao carregar dados da barraca: ${err.message || "Falha de rede"}`, "error");
  }
}

function renderizarDetalheBarracaLoja(produtos, pedidos, { totalApi = pedidos.length, truncado = false } = {}) {
  const confirmados = pedidos.filter((p) => String(p.status || "").toUpperCase() === "CONFIRMADO");
  let faturamentoTotal = 0;
  let unidadesVendidas = 0;
  const vendasPorItem = new Map(); // item_id -> { qtd, receita }

  for (const ped of confirmados) {
    faturamentoTotal += Number(ped.total || 0);
    for (const it of ped.itens || []) {
      const id = String(it.item_id || "");
      const qtd = Number(it.quantidade || 0);
      const precoUnit = Number(it.preco_unitario || 0);
      const sub = Number(it.subtotal || qtd * precoUnit);
      unidadesVendidas += qtd;
      const atual = vendasPorItem.get(id) || { qtd: 0, receita: 0 };
      atual.qtd += qtd;
      atual.receita += sub;
      vendasPorItem.set(id, atual);
    }
  }

  const qtdPedidos = confirmados.length;
  const ticketMedio = qtdPedidos > 0 ? faturamentoTotal / qtdPedidos : 0;
  const estoqueDisp = produtos.reduce((acc, p) => acc + Number(p.quantidade_disponivel || 0), 0);
  const estoqueRes = produtos.reduce((acc, p) => acc + Number(p.quantidade_reservada || 0), 0);

  const elFat = $("loja-kpi-faturamento");
  const elPed = $("loja-kpi-pedidos");
  const elUni = $("loja-kpi-unidades");
  const elTik = $("loja-kpi-ticket");
  const elEst = $("loja-kpi-estoque");
  const elRes = $("loja-kpi-reservado");
  if (elFat) elFat.textContent = moeda(faturamentoTotal);
  if (elPed) elPed.textContent = String(qtdPedidos);
  if (elUni) elUni.textContent = `${unidadesVendidas} un vendidas`;
  if (elTik) elTik.textContent = moeda(ticketMedio);
  if (elEst) elEst.textContent = `${estoqueDisp} un`;
  if (elRes) elRes.textContent = `${estoqueRes} em cota`;

  // Monta séries consolidadas por produto
  const series = produtos
    .map((p) => {
      const stat = vendasPorItem.get(String(p.id)) || { qtd: 0, receita: 0 };
      return {
        id: p.id,
        nome: p.nome,
        descricao: p.descricao || "",
        preco: Number(p.preco || 0),
        disp: Number(p.quantidade_disponivel || 0),
        res: Number(p.quantidade_reservada || 0),
        qtdVendida: stat.qtd,
        receita: stat.receita,
      };
    })
    .sort((a, b) => b.receita - a.receita || b.disp - a.disp);

  // Gráfico de barras horizontais (HTML/CSS puro)
  const graficoEl = $("loja-grafico-vendas");
  const graficoSub = $("loja-grafico-sub");
  if (graficoEl) {
    const comVendas = series.filter((s) => s.receita > 0);
    if (!comVendas.length) {
      if (graficoSub) graficoSub.textContent = "Nenhuma venda confirmada registrada para esta barraca ainda";
      graficoEl.innerHTML = `<div style="color:var(--text-dim); font-size:0.9rem; padding:10px 0;">Realize vendas nesta barraca (modo online/async ou offline sincronizado) para visualizar o gráfico de faturamento por produto.</div>`;
    } else {
      const maxReceita = Math.max(...comVendas.map((s) => s.receita), 0.01);
      if (graficoSub) {
        const avisoParcial = truncado ? ` · Base parcial (${pedidos.length} de ${totalApi} pedidos)` : "";
        graficoSub.textContent = `${comVendas.length} produto(s) com vendas · Total ${moeda(faturamentoTotal)}${avisoParcial}`;
      }
      graficoEl.innerHTML = `<div style="display:flex; flex-direction:column; gap:10px;">${comVendas
        .map((s) => {
          const pctLargura = Math.max(4, Math.round((s.receita / maxReceita) * 100));
          const pctTotal = faturamentoTotal > 0 ? Math.round((s.receita / faturamentoTotal) * 100) : 0;
          return `
            <div>
              <div style="display:flex; justify-content:space-between; align-items:baseline; gap:8px; margin-bottom:4px; font-size:0.86rem;">
                <strong>${esc(s.nome)}</strong>
                <span class="mono" style="color:var(--text-dim);">${s.qtdVendida} un · <strong style="color:var(--text);">${moeda(s.receita)}</strong> (${pctTotal}%)</span>
              </div>
              <div class="q-track" style="height:10px;">
                <div class="q-fill" style="width:${pctLargura}%; height:100%;"></div>
              </div>
            </div>
          `;
        })
        .join("")}</div>`;
    }
  }

  // Tabela de produtos & receita
  const tbody = $("tabela-loja-detalhe-produtos");
  if (!tbody) return;
  if (!series.length) {
    tbody.innerHTML = `<tr><td colspan="6" style="text-align:center; color:var(--text-dim);">Nenhum produto cadastrado no catálogo desta barraca.</td></tr>`;
    return;
  }
  tbody.innerHTML = series
    .map(
      (s) => `
      <tr>
        <td>
          <strong>${esc(s.nome)}</strong>
          ${s.descricao ? `<br /><span style="font-size:0.78rem; color:var(--text-dim);">${esc(s.descricao)}</span>` : ""}
        </td>
        <td class="mono">${moeda(s.preco)}</td>
        <td class="num">${s.disp} un</td>
        <td class="num">${s.res} un</td>
        <td class="num">${s.qtdVendida} un</td>
        <td class="mono"><strong>${moeda(s.receita)}</strong></td>
      </tr>
    `
    )
    .join("");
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
  const tbody = $(
    escopo === "admin"
      ? "tabela-audit-admin"
      : escopo === "loja"
        ? "tabela-audit-loja"
        : "tabela-audit-pdv"
  );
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
  const tbody = $(
    escopo === "admin"
      ? "tabela-audit-admin"
      : escopo === "loja"
        ? "tabela-audit-loja"
        : "tabela-audit-pdv"
  );
  if (isOffline()) {
    if (tbody) {
      tbody.innerHTML = `<tr><td colspan="7" style="color:var(--text-dim);">Dispositivo em Modo Offline — reconecte para consultar a trilha de auditoria.</td></tr>`;
    }
    toast("Modo Offline ativo: auditoria requer conexão com o servidor.", "warning");
    return;
  }

  const prefixo = escopo === "admin" ? "audit-admin" : escopo === "loja" ? "audit-loja" : "audit-pdv";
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
    } else if (escopo === "loja") {
      state.auditoriaLoja = itens;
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
  state.modoFilaAsync = Boolean(await getSessaoValor("modo_fila_async", false));
  state.auth = await getSessaoValor("auth", null);
  state.catalogo = await listarCatalogoCotas();
  state.filaVendas = state.auth?.barraca_id ? await listarFilaVendas(state.auth.barraca_id) : [];
  if (!state.auth) {
    await atualizarPendentesLogin();
  }

  $("input-api-url").value = await getApiBaseUrl();
  $("chk-modo-demo").checked = state.modoDemoLocal;
  const chkAsync = $("chk-modo-fila-async");
  if (chkAsync) chkAsync.checked = state.modoFilaAsync;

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
      carregarLojasAdmin();
    } else if (state.auth.role === "LOJA") {
      carregarBarracasLoja();
    } else {
      sincronizarCatalogoECotasOnline().catch(() => {});
    }
  }
}

inicializar();
