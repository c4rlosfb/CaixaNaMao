/* Camada IndexedDB do CaixaNaMao PWA (caixanamao_offline_db) */

const DB_NAME = "caixanamao_offline_db";
const DB_VERSION = 1;
const LS_TERMINAL_KEY = "caixanamao_terminal_id";
const LS_API_URL_KEY = "caixanamao_api_base_url";

export function gerarUUID() {
  if (typeof crypto !== "undefined" && typeof crypto.randomUUID === "function") {
    return crypto.randomUUID();
  }
  return "xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx".replace(/[xy]/g, (c) => {
    const r = (Math.random() * 16) | 0;
    const v = c === "x" ? r : (r & 0x3) | 0x8;
    return v.toString(16);
  });
}

function abrirBanco() {
  return new Promise((resolve, reject) => {
    const req = indexedDB.open(DB_NAME, DB_VERSION);

    req.onupgradeneeded = (event) => {
      const db = event.target.result;
      if (!db.objectStoreNames.contains("sessao")) {
        db.createObjectStore("sessao", { keyPath: "chave" });
      }
      if (!db.objectStoreNames.contains("catalogo_cotas")) {
        db.createObjectStore("catalogo_cotas", { keyPath: "item_id" });
      }
      if (!db.objectStoreNames.contains("fila_vendas_offline")) {
        const store = db.createObjectStore("fila_vendas_offline", { keyPath: "pedido_id" });
        store.createIndex("by_status", "status", { unique: false });
      }
    };

    req.onsuccess = () => resolve(req.result);
    req.onerror = () => reject(req.error || new Error("Falha ao abrir IndexedDB"));
  });
}

function reqPromise(request) {
  return new Promise((resolve, reject) => {
    request.onsuccess = () => resolve(request.result);
    request.onerror = () => reject(request.error);
  });
}

function txDone(tx) {
  return new Promise((resolve, reject) => {
    tx.oncomplete = () => resolve();
    tx.onerror = () => reject(tx.error);
    tx.onabort = () => reject(tx.error || new Error("Transacao abortada no IndexedDB"));
  });
}

export async function getSessaoValor(chave, padrao = null) {
  const db = await abrirBanco();
  try {
    const tx = db.transaction("sessao", "readonly");
    const item = await reqPromise(tx.objectStore("sessao").get(chave));
    await txDone(tx);
    return item ? item.valor : padrao;
  } finally {
    db.close();
  }
}

export async function setSessaoValor(chave, valor) {
  const db = await abrirBanco();
  try {
    const tx = db.transaction("sessao", "readwrite");
    tx.objectStore("sessao").put({ chave, valor, atualizado_em: new Date().toISOString() });
    await txDone(tx);
  } finally {
    db.close();
  }
}

export async function obterOuCriarTerminalId() {
  let terminalId = await getSessaoValor("terminal_id", null);
  if (!terminalId) {
    terminalId = localStorage.getItem(LS_TERMINAL_KEY);
  }
  if (!terminalId) {
    terminalId = gerarUUID();
  }
  localStorage.setItem(LS_TERMINAL_KEY, terminalId);
  await setSessaoValor("terminal_id", terminalId);
  return terminalId;
}

export async function getApiBaseUrl() {
  const salvo = await getSessaoValor("api_base_url", null);
  if (salvo) return salvo;
  const lsVal = localStorage.getItem(LS_API_URL_KEY);
  if (lsVal) return lsVal;
  const origin = window.location.origin;
  if (origin && origin.startsWith("http")) {
    // Servido por HTTPS (borda TLS da issue #18): a API vive na MESMA origem,
    // então usá-la evita Mixed Content. O atalho ":8080/:8081 -> :8000" só vale em
    // desenvolvimento HTTP.
    if (origin.startsWith("https:")) return origin;
    return origin.includes(":8080") || origin.includes(":8081") ? "http://localhost:8000" : origin;
  }
  return "http://localhost:8000";
}

export async function setApiBaseUrl(url) {
  const limpa = String(url || "").trim().replace(/\/+$/, "");
  localStorage.setItem(LS_API_URL_KEY, limpa);
  await setSessaoValor("api_base_url", limpa);
  return limpa;
}

export async function limparSessaoAuth() {
  const db = await abrirBanco();
  try {
    const tx = db.transaction(["sessao", "catalogo_cotas"], "readwrite");
    tx.objectStore("sessao").delete("auth");
    tx.objectStore("catalogo_cotas").clear();
    await txDone(tx);
  } finally {
    db.close();
  }
}

export async function salvarCatalogoCotas(itens) {
  const db = await abrirBanco();
  try {
    const tx = db.transaction("catalogo_cotas", "readwrite");
    const store = tx.objectStore("catalogo_cotas");
    store.clear();
    for (const item of itens) {
      store.put(item);
    }
    await txDone(tx);
  } finally {
    db.close();
  }
}

export async function listarCatalogoCotas() {
  const db = await abrirBanco();
  try {
    const tx = db.transaction("catalogo_cotas", "readonly");
    const itens = await reqPromise(tx.objectStore("catalogo_cotas").getAll());
    await txDone(tx);
    return (itens || []).sort((a, b) => a.nome.localeCompare(b.nome, "pt-BR"));
  } finally {
    db.close();
  }
}

export async function atualizarCotasLocaisAposSync(cotasAtualizadas) {
  if (!Array.isArray(cotasAtualizadas) || cotasAtualizadas.length === 0) return;
  const mapa = new Map(cotasAtualizadas.map((c) => [c.item_id, c]));
  const db = await abrirBanco();
  try {
    const tx = db.transaction("catalogo_cotas", "readwrite");
    const store = tx.objectStore("catalogo_cotas");
    const todos = await reqPromise(store.getAll());
    for (const item of todos) {
      const cota = mapa.get(item.item_id);
      if (cota) {
        item.cota_local_disponivel = Number(cota.quantidade_alocada ?? 0);
        item.expira_em = cota.expira_em || item.expira_em || null;
        store.put(item);
      }
    }
    await txDone(tx);
  } finally {
    db.close();
  }
}

export async function registrarVendaOfflineAtomica(venda) {
  const db = await abrirBanco();
  try {
    const tx = db.transaction(["catalogo_cotas", "fila_vendas_offline"], "readwrite");
    const catStore = tx.objectStore("catalogo_cotas");
    const filaStore = tx.objectStore("fila_vendas_offline");

    try {
      // Fase 1: ler e validar TODOS os itens antes de qualquer gravacao
      const itensCarregados = new Map();
      for (const itemCarrinho of venda.itens) {
        let itemDb = itensCarregados.get(itemCarrinho.item_id);
        if (!itemDb) {
          itemDb = await reqPromise(catStore.get(itemCarrinho.item_id));
          if (!itemDb) {
            throw new Error(`Item ${itemCarrinho.nome || itemCarrinho.item_id} nao encontrado no catalogo local.`);
          }
          itensCarregados.set(itemCarrinho.item_id, itemDb);
        }
        const cotaAtual = Number(itemDb.cota_local_disponivel || 0);
        if (cotaAtual < itemCarrinho.quantidade) {
          throw new Error(
            `Cota local insuficiente para ${itemDb.nome} (disponivel: ${cotaAtual}, pedido: ${itemCarrinho.quantidade}).`
          );
        }
        itemDb.cota_local_disponivel = cotaAtual - itemCarrinho.quantidade;
        itemDb.atualizado_em = new Date().toISOString();
      }

      // Fase 2: persistir todos os debitos e a venda atomicamente
      for (const itemDb of itensCarregados.values()) {
        catStore.put(itemDb);
      }

      filaStore.put({
        pedido_id: venda.pedido_id,
        terminal_id: venda.terminal_id,
        barraca_id: venda.barraca_id,
        itens: venda.itens,
        total: venda.total,
        criado_em_offline: venda.criado_em_offline,
        status: "PENDENTE_SYNC",
        correlation_id: null,
        detalhe_sync: "Aguardando sincronizacao",
      });

      await txDone(tx);
    } catch (err) {
      try {
        tx.abort();
      } catch {
        // transacao ja pode ter sido encerrada pelo IndexedDB
      }
      throw err;
    }
  } finally {
    db.close();
  }
}

export async function listarFilaVendas(barracaId = null) {
  const db = await abrirBanco();
  try {
    const tx = db.transaction("fila_vendas_offline", "readonly");
    const todas = await reqPromise(tx.objectStore("fila_vendas_offline").getAll());
    await txDone(tx);
    const filtradas =
      barracaId !== null && barracaId !== undefined
        ? (todas || []).filter((v) => String(v.barraca_id) === String(barracaId))
        : todas || [];
    return filtradas.sort((a, b) =>
      String(b.criado_em_offline).localeCompare(String(a.criado_em_offline))
    );
  } finally {
    db.close();
  }
}

export async function listarVendasPendentes(barracaId = null) {
  const todas = await listarFilaVendas(barracaId);
  return todas.filter((v) => v.status === "PENDENTE_SYNC" || v.status === "ERRO");
}

export async function atualizarStatusVendasSync(resultados, correlationId) {
  const db = await abrirBanco();
  try {
    const tx = db.transaction("fila_vendas_offline", "readwrite");
    const store = tx.objectStore("fila_vendas_offline");
    for (const res of resultados) {
      const existente = await reqPromise(store.get(res.pedido_id));
      if (!existente) continue;
      if (res.status === "SINCRONIZADO" || res.status === "SINCRONIZADO_ANTERIORMENTE") {
        existente.status = res.status;
        existente.detalhe_sync =
          res.status === "SINCRONIZADO_ANTERIORMENTE"
            ? "Idempotente (ja processado anteriormente)"
            : "Confirmado no backend";
      } else {
        existente.status = "ERRO";
        existente.detalhe_sync = res.mensagem || res.status || "Erro ao sincronizar";
      }
      existente.correlation_id = correlationId || existente.correlation_id;
      existente.sincronizado_em = new Date().toISOString();
      store.put(existente);
    }
    await txDone(tx);
  } finally {
    db.close();
  }
}

export async function limparVendasSincronizadas(barracaId = null) {
  const db = await abrirBanco();
  try {
    const tx = db.transaction("fila_vendas_offline", "readwrite");
    const store = tx.objectStore("fila_vendas_offline");
    const todas = await reqPromise(store.getAll());
    for (const venda of todas) {
      // Filtra por barraca_id ativo, permitindo limpar tambem registros legados sem barraca_id
      if (
        barracaId !== null &&
        barracaId !== undefined &&
        venda.barraca_id !== null &&
        venda.barraca_id !== undefined &&
        String(venda.barraca_id) !== String(barracaId)
      ) {
        continue;
      }
      if (venda.status === "SINCRONIZADO" || venda.status === "SINCRONIZADO_ANTERIORMENTE") {
        store.delete(venda.pedido_id);
      }
    }
    await txDone(tx);
  } finally {
    db.close();
  }
}
