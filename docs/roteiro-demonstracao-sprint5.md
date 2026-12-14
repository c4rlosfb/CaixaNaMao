# Roteiro de Demonstração — Sprint 5

> **Projeto:** CaixaNaMão
> **Sprint:** 5 — entrega final
> **Issue:** #22 — ambiente e roteiro para demonstração prática
> **Script de resiliência:** [`scripts/demonstracao_resiliencia.sh`](../scripts/demonstracao_resiliencia.sh)
> **Arquitetura:** [`arquitetura.md`](arquitetura.md) · **Relatório:** [issue #20](https://github.com/c4rlosfb/CaixaNaMao/issues/20) (documento técnico final)

> **Sprint 6:** este roteiro cobre a venda/offline/Escrow da Sprint 5. Para
> réplicas, `202 Accepted`/SSE, auditoria SQS e hierarquia de lojas, use o
> [`roteiro-demonstracao-sprint6.md`](roteiro-demonstracao-sprint6.md).

Este roteiro cobre a demonstração da stack completa: ambiente, login, PDV
offline, cotas, painel ADMIN, auditoria e a derrubada controlada do
`servico-estoque` para mostrar tolerância a falhas. Ele substitui o roteiro da
Sprint 3 para a defesa final; o roteiro antigo continua no histórico.

## 1. Pré-requisitos

- Docker Desktop/Engine com Compose v2;
- repositório na raiz, `.env` criado (`bash scripts/deploy.sh` ou cópia de
  `.env.example` para uma demo local);
- portas `8000`, `8001`, `8002`, `8003`, `8080`, `8081`, `4566` e `5432`
  livres (a borda TLS também usa `8443` e `8080`);
- navegador atualizado e, para o Modo Demo, JavaScript/IndexedDB habilitados.

> [!WARNING]
> O overlay `docker-compose.demo.yml` habilita `PERMITIR_DEV_TOKENS=true` e
> `PERMITIR_REESTOQUE_DEMO=true`. Use-o **somente na apresentação**. Em
> homologação/produção, suba novamente sem esse overlay.

## 2. Subir o ambiente

### 2.1 Demo local completa

```bash
cd CaixaNaMao
docker compose -f docker-compose.yml -f docker-compose.demo.yml up -d --build
docker compose -f docker-compose.yml -f docker-compose.demo.yml ps
```

Aguarde os serviços de aplicação ficarem `healthy`:

```bash
for url in \
  http://127.0.0.1:8000/health \
  http://127.0.0.1:8001/health \
  http://127.0.0.1:8002/health \
  http://127.0.0.1:8003/health; do
  printf '%s -> ' "$url"
  curl -s -o /dev/null -w '%{http_code}\n' "$url"
done
```

Esperado: `200` nos quatro serviços. O PWA fica em
`http://localhost:8080/`.

### 2.2 Alternativa homolog (loopback)

```bash
docker compose -f docker-compose.yml -f docker-compose.homolog.yml up -d --build
```

O PWA é publicado em `127.0.0.1:8081` (acesse pelo túnel
`ssh -L 8080:127.0.0.1:8081 ...` e abra `http://localhost:8080/`). Para a borda
TLS, acrescente `-f docker-compose.tls.yml` e use
`https://localhost:8443/` (certificado local de homologação).

## 3. Preparar dados e acessos

### 3.1 Restaurar o estoque da demonstração

Com o overlay demo ativo:

```bash
curl -fsS -X POST http://127.0.0.1:8000/produtos/reestocar
```

Isso chama o reset idempotente do estoque e limpa as cotas dos itens de
demonstração (invariante Escrow da issue #80). Também é possível usar:

```bash
bash scripts/reset_estoque.sh
```

### 3.2 Credenciais e modos de login

No **Modo Demo Local** do PWA (sem backend real):

| Conta | Login | Senha |
|---|---|---|
| Barraca 01 | `barraca01` | `123456` |
| Barraca 02 | `barraca02` | `123456` |
| Administrador | `admin` | `admin123` |

Com backend real e seed padrão:

| Conta | Login | Senha |
|---|---|---|
| Barraca 01 | `barraca01` | `barraca-demo-123` |
| Barraca 02 | `barraca02` | `barraca-demo-123` |
| Administrador | `admin` | `admin-demo-123` |

> Em um `.env` novo gerado por `scripts/deploy.sh`, as senhas de seed são
> aleatórias. Consulte `SEED_ADMIN_SENHA`/`SEED_BARRACA_SENHA` no `.env`
> (permissão `0600`) ou faça login OAuth.

OAuth Google/GitHub exige credenciais reais em `OAUTH_*` e redirect URI
cadastrada. Para a defesa sem rede, use o **Modo Demo Local**; ele exercita o
mesmo fluxo PKCE com o mock local.

## 4. Roteiro da apresentação (15–20 min)

### Bloco 1 — Login e arquitetura (2 min)

1. Abra `http://localhost:8080/` e mostre a tela de login.
2. Faça login como `barraca01` (backend real ou Modo Demo).
3. Explique a borda: PWA/API na mesma origem no TLS, JWT validado localmente
   pelos serviços de negócio e `terminal_id` por aparelho.

### Bloco 2 — PDV online e concorrência (3 min)

1. Mostre o catálogo e o saldo da barraca.
2. Adicione 1 unidade de **Água mineral** (estoque unitário) e conclua uma
   venda.
3. Repita em outro terminal/aba com o mesmo item: o segundo pedido deve ser
   rejeitado por saldo/lock, comprovando a exclusão mútua.
4. Mostre o log com `X-Correlation-ID`:

```bash
docker compose logs servico-pedidos servico-estoque | grep "<UUID>"
```

### Bloco 3 — Offline-first e sincronização (3 min)

1. No PWA, ative **Forçar Modo Offline**.
2. Registre uma venda no PDV; ela entra na fila local (IndexedDB) e o badge
   mostra a pendência.
3. Desative o modo offline e clique em **Sincronizar agora**.
4. Mostre o resultado `SINCRONIZADO` e a atualização das cotas locais.
5. Se houver venda de item sem cota, mostre o status de erro isolado sem
   abortar as demais vendas do lote.

### Bloco 4 — Cotas seletivas e ADMIN (3 min)

1. Em **Puxar Cota**, aloque unidades para um item e abra **Devolver Cota**;
   devolva apenas uma parte e mostre que os demais itens continuam alocados.
2. Entre como `admin`, abra o painel de cotas presas e mostre os botões
   **Revogar Item** e **Revogar Terminal**.
3. Revogue apenas um item e confirme que as outras cotas do mesmo terminal
   permanecem; depois revogue o terminal inteiro.
4. Mostre a auditoria (`GET /audit/acoes` ou painel) com `COTA_REVOGADA_ADMIN`,
   `parcial` e os itens afetados.

### Bloco 5 — Resiliência com serviço derrubado (4 min)

Com a stack real (não o mock), execute:

```bash
bash scripts/demonstracao_resiliencia.sh
```

O script:

1. confere `pedidos` e `estoque` saudáveis;
2. obtém um token de demonstração via `/produtos/dev-tokens`;
3. faz um pedido de controle (`201`);
4. **derruba apenas `servico-estoque`** com `docker compose stop`;
5. tenta novo pedido e exige falha controlada (4xx/5xx), sem resposta 201;
6. reinicia o estoque, aguarda `/health` e repete o pedido até a recuperação;
7. restaura o serviço mesmo se houver erro no meio do roteiro.

O Circuit Breaker no `servico-pedidos` evita que cada tentativa fique presa no
gRPC durante a indisponibilidade; depois do restart, o cliente volta a
reservar. Mostre também:

```bash
docker compose logs --tail=40 servico-pedidos | grep -i "circuit\|estoque"
```

> Se a recuperação exceder a janela do Circuit Breaker, o script repete por até
> 30 segundos. Não execute este bloco em produção.

### Bloco 6 — Auditoria e encerramento (2 min)

1. Mostre a trilha de auditoria com autor, `barraca_id`, `terminal_id`,
   `correlation_id` e `sucesso`.
2. Mostre que `POST /audit/events` não é exposto na borda TLS; apenas
   `GET /audit/acoes` é público para o PWA autenticado.
3. Encerre a demo e remova os containers (sem apagar volumes de produção):

```bash
docker compose -f docker-compose.yml -f docker-compose.demo.yml down
```

## 5. Checklist de sucesso

- [ ] Serviços `pedidos`, `auth`, `estoque` e `notificacoes` respondem 200 em `/health`;
- [ ] Login local funciona; OAuth ou Modo Demo documentado conforme a sessão;
- [ ] Venda online confirmada e venda concorrente rejeitada;
- [ ] Venda offline entra na fila e sincroniza após reconexão;
- [ ] Devolução parcial preserva as demais cotas; “Devolver Tudo” funciona;
- [ ] ADMIN revoga um item sem zerar o terminal e revoga o terminal quando pedido;
- [ ] Auditoria mostra `parcial`/`itens` nas operações administrativas;
- [ ] Script de resiliência derruba e recupera o estoque, comprovando falha controlada;
- [ ] Nenhum erro de console no PWA (DevTools → Console).

## 6. Problemas comuns

| Sintoma | Verificação |
|---|---|
| PWA em branco/404 | `docker compose ps`; porta `8080` (ou `8081` no homolog) está publicada? |
| Login retorna 401 | Seed aplicado? Senha correta? Em `.env` novo, consulte `SEED_*` |
| Catálogo vazio | `POST /produtos/reestocar`; verifique `GET /produtos` com token |
| Sync falha por rede | PWA sem internet? Verifique `/health` e o modo offline do navegador |
| Estoque não volta após o script | `docker compose start servico-estoque`; aguarde health |
| OAuth redireciona para erro | `OAUTH_ALLOWED_REDIRECT_URIS` e redirect URI do provedor devem coincidir |
