# CaixaNaMão PWA — Aplicativo Offline-First (Issue #53)

Progressive Web App estático puro (**HTML5 + CSS local + Vanilla JS modular**), sem dependências de CDN externa e sem Node.js em runtime — pronto para ser servido pelo `nginx:alpine` (~5–15 MB de RAM na EC2 `t3.micro`) ou em HTTPS (GitHub Pages / CloudFront).

## Recursos Implementados

- **Service Worker (`sw.js`)**: pré-cache do App Shell (`Cache-First`) garantindo recarregamento completo (`F5`) em Modo Avião sem erro de rede.
- **Persistência em `IndexedDB` (`caixanamao_offline_db`)**:
  - Store `sessao`: persiste `terminal_id` (UUIDv4 gerado no primeiro acesso e mantido fixo mesmo após logout/login), URL da API configurável em runtime (sem rebuild quando o IP do Sandbox muda) e sessão JWT.
  - Store `catalogo_cotas`: armazena o catálogo da barraca autenticada com `saldo_geral_conhecido` e `cota_local_disponivel`.
  - Store `fila_vendas_offline`: enfileira vendas feitas offline com `pedido_id` (UUIDv4) e registra `X-Correlation-ID` retornado na sincronização em lote.
- **3 Telas Enxutas**:
  1. **Login & Endpoint (`#tela-login`)**: login unificado (`BARRACA` ou `ADMIN`), campo editável da URL da API Backend + teste `/health` e Modo Demo Local opcional (desligado por padrão) para testar 2 barracas + ADMIN sem servidor.
  2. **PDV da Barraca (`#tela-pdv`)**: status `🟢 ONLINE` / `🟠 OFFLINE (Modo Avião)`, toggle **Forçar Modo Offline**, **📥 Puxar Cota**, **📤 Devolver Cota**, venda offline com transação atômica no `IndexedDB`, e **🔄 Sincronizar Agora** (além de auto-sync ao voltar online).
  3. **Painel `ADMIN` (`#tela-admin`)**: gestão de barracas (`/auth/admin/barracas`) e **Escrow Recovery** para listar e revogar cotas presas por `terminal_id`.

## Como Testar Localmente (Sem Node.js)

```bash
cd frontend-pwa
python3 -m http.server 8080
```

Acesse `http://localhost:8080/` no Chrome/Edge:
1. Abra **DevTools → Application** e verifique `Manifest`, `Service Workers` (`activated and is running`) e `IndexedDB` (`caixanamao_offline_db`).
2. Marque **Modo Demo Local** (ou aponte a URL da API para o backend em execução) e entre com `barraca01` / `123456`.
3. Clique em **📥 Puxar Cota para este Aparelho** e aloque unidades.
4. Ative **DevTools → Network → Offline** (ou o botão **Forçar Modo Offline**) e pressione **`F5`**: o aplicativo recarrega integralmente offline.
5. Realize vendas offline (observando o abatimento de `Cota Local` e o incremento da `Fila de Sync`).
6. Volte para online e clique em **🔄 Sincronizar Agora** (ou aguarde o evento `online`).
