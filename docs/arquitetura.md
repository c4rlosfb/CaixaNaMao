# Documento de Definição e Planejamento da Arquitetura

> **Projeto:** CaixaNaMão
> **Sprint:** 6 — fechamento da arquitetura de réplicas, mensageria e hierarquia
> **Autor:** c4rlosfb; revisão da equipe CaixaNaMão
> **Status:** Aprovado — arquitetura implementada e validada localmente
> **Última atualização:** 2026-12-14

---

## 1. Visão Geral

O **CaixaNaMão** é uma plataforma distribuída para vendedores ambulantes. Terminais
móveis (PWA) operam o PDV online e offline; a API coordena estoque, pedidos,
autenticação e notificações. A Sprint 6 acrescentou três mudanças estruturais:

1. **mensageria na entrada** — `POST /pedidos/async` responde `202 Accepted` e
   publica um comando SQS para um worker com *competing consumers*; o
   acompanhamento é feito por SSE;
2. **réplicas horizontais** — os quatro microsserviços sobem com duas réplicas
   cada no overlay de produção/homologação, atrás de uma borda nginx com DNS
   dinâmico; o tráfego interno Pedidos → Estoque usa gRPC com `round_robin`;
3. **hierarquia de três níveis** — `ADMIN → LOJA → BARRACA`, com `loja_id` no
   banco, no JWT e nas consultas de auditoria.

A trilha de auditoria também foi desacoplada: os serviços produtores publicam na
fila `caixanamao-auditoria-eventos`, consumida por um worker do `servico-autenticacao`.

### Requisitos Não-Funcionais Determinantes

| Requisito | Meta/estado atual |
|---|---|
| Consistência de estoque | Forte para a reserva e para o ledger de movimentações |
| Disponibilidade | Réplicas por serviço e continuidade durante a queda de uma réplica de aplicação |
| Latência interna | gRPC para Pedidos → Estoque; SQS apenas para fluxos desacoplados |
| Escalabilidade | Horizontal por serviço; réplicas compartilham PostgreSQL e Redis |
| Tolerância a falhas | Retry/DLQ, Circuit Breaker, Redis Lock, SSE com histórico em Redis |
| Operação econômica | Overlay de réplicas com `mem_limit` para caber na EC2 `t3.micro` |

---

## 2. Diagrama de Componentes

```mermaid
flowchart LR
    subgraph CLIENTES["Clientes"]
        PWA["PWA Offline-First<br/>IndexedDB + Service Worker"]
        BARRACA["BARRACA<br/>PDV online/offline"]
        GESTAO["ADMIN / LOJA<br/>painel de gestão"]
    end

    subgraph BORDA["Borda HTTPS"]
        EDGE["edge-tls (nginx)<br/>:8443 TLS · :8080 redirect"]
        GW["API Gateway HTTPS<br/>(opcional em nuvem)"]
    end

    subgraph APP["Microsserviços — 2 réplicas por serviço"]
        AUTH["servico-autenticacao :8001<br/>OAuth/PKCE · JWT · RBAC<br/>worker de auditoria SQS"]
        PED["servico-pedidos :8000<br/>REST · comandos SQS<br/>worker + SSE"]
        EST["servico-estoque :50051 gRPC<br/>health :8002<br/>Escrow + Redis Lock"]
        NOT["servico-notificacoes :8003<br/>consumidor SQS<br/>idempotência"]
    end

    subgraph DADOS["Dados e mensageria"]
        PG[("PostgreSQL 16<br/>primário")]
        REP[("postgres-replica<br/>hot standby")]
        REDIS[("Redis 7<br/>lock + idempotência<br/>+ histórico SSE")]
        QCMD[["SQS caixanamao-comandos-pedidos<br/>+ DLQ"]]
        QPED[["SQS caixanamao-pedidos-criados<br/>+ DLQ"]]
        QEST[["SQS caixanamao-estoque-atualizado<br/>+ DLQ"]]
        QAUD[["SQS caixanamao-auditoria-eventos<br/>+ DLQ"]]
        LS[["LocalStack 3<br/>dev opcional"]]
    end

    subgraph DBS["Databases lógicos"]
        PDB[("pedidos_db")]
        EDB[("estoque_db")]
        ADB[("autenticacao_db")]
    end

    PWA --> BARRACA
    PWA --> GESTAO
    BARRACA -->|HTTPS REST/SSE| EDGE
    GESTAO -->|HTTPS REST| EDGE
    EDGE -.->|alternativa em nuvem| GW
    GW --> AUTH
    GW --> PED
    EDGE --> AUTH
    EDGE --> PED
    PED -->|gRPC dns:/// round_robin| EST
    PED -->|publica comando| QCMD
    QCMD -->|competing consumers| PED
    PED -->|publica evento| QPED
    EST -->|publica evento| QEST
    PED -->|auditoria best-effort| QAUD
    EST -->|auditoria best-effort| QAUD
    QAUD -->|worker idempotente| AUTH
    QPED --> NOT
    QEST --> NOT
    QPED -.->|dev| LS
    QEST -.->|dev| LS
    QCMD -.->|dev| LS
    QAUD -.->|dev| LS
    PED --> PDB
    AUTH --> ADB
    EST --> EDB
    PED -.->|GET /pedidos| REP
    AUTH -.->|GET /audit/acoes| REP
    PDB --> PG
    EDB --> PG
    ADB --> PG
    PG -->|WAL streaming| REP
    EST --> REDIS
    PED --> REDIS
    NOT --> REDIS
```

### 2.1 Leitura do diagrama

- **Borda:** em produção/homologação autocontida, o `edge-tls` serve o PWA e
  faz proxy same-origin para `/auth/*`, `/pedidos/*`, `/eventos` e `/audit/*`.
  O container `frontend-pwa` fica no profile `standalone-pwa` nessa topologia,
  evitando um nginx redundante na `t3.micro`. O API Gateway é uma alternativa
  de nuvem, não um segundo caminho simultâneo.
- **Aplicação:** cada serviço tem duas réplicas no overlay de réplicas; a borda
  resolve os nomes pelo DNS do Compose (nginx `resolver 127.0.0.11`) e o
  `servico-pedidos` usa `dns:///servico-estoque:50051` com `round_robin`.
- **Dados:** todas as escritas vão ao primário. `GET /pedidos` e `GET
  /audit/acoes` podem ler a réplica quando `DATABASE_READ_URL` está definida;
  login, refresh, reservas e mutações permanecem no primário.
- **Mensageria:** as quatro filas são Standard com DLQ. A fila de comandos é o
  caminho assíncrono de criação; as filas de pedidos/estoque alimentam
  notificações; a fila de auditoria alimenta o worker de autenticação.

---

## 3. Microsserviços

### 3.1 servico-autenticacao

| Atributo | Detalhe |
|---|---|
| **Linguagem/framework** | Python 3.12 + FastAPI |
| **Porta** | 8001 (HTTP; somente loopback na borda TLS; 2 réplicas no overlay) |
| **Banco** | `autenticacao_db` (PostgreSQL) |
| **Responsabilidade** | Login local/OAuth, JWT/refresh, RBAC de três níveis, lojas/barracas e auditoria append-only; consumidor da fila de auditoria |

**Endpoints principais:**

```text
POST /auth/login                    → login local; JWT + refresh
POST /auth/refresh                  → renovação do access token
GET  /auth/me                       → perfil do operador
GET  /auth/oauth/{provider}/login   → início do Authorization Code + PKCE
POST /auth/oauth/{provider}/callback→ callback PKCE; cria sessão
GET  /auth/admin/lojas              → lista lojas (ADMIN)
POST /auth/admin/lojas              → cria loja (ADMIN)
PATCH /auth/admin/lojas/{id}        → renomeia/ativa/desativa loja (ADMIN)
GET  /auth/admin/barracas           → lista barracas (ADMIN)
POST /auth/admin/barracas           → cria barraca, opcionalmente com loja_id
GET  /auth/loja/barracas            → lista barracas da própria loja (LOJA)
POST /auth/loja/barracas            → cria barraca na própria loja (LOJA)
GET  /audit/acoes                   → trilha com escopo por role/loja
POST /audit/events                  → ingestão interna autenticada
GET  /health                        → status + instance_id + auditoria_sqs
```

**Modelo de dados (`autenticacao_db`):**

```text
lojas (id UUID PK, nome, slug UNIQUE, ativa, criado_em)
barracas (id UUID PK, loja_id UUID NOT NULL FK, nome, login, senha_hash, ativa)
usuarios (id UUID PK, nome, login UNIQUE, email, senha_hash,
          role ADMIN|LOJA|BARRACA, barraca_id UUID NULL, loja_id UUID NULL,
          ativo, criado_em)
refresh_tokens (id UUID PK, usuario_id FK, token_hash UNIQUE, expira_em, revogado)
oauth_states (state UNIQUE, code_challenge, redirect_uri, expira_em)
audit_logs (id UUID PK, criado_em, ator, role, barraca_id, loja_id, terminal_id,
            acao, recurso_tipo, recurso_id, sucesso, detalhes JSONB,
            correlation_id, request_id)  -- append-only por trigger
```

A migration `0003_hierarquia_lojas.py` cria `lojas`, adiciona `loja_id` em
barracas/usuarios/auditoria e mantém a loja padrão
`cccccccc-3333-3333-3333-333333333333` para os dados da v1. O `loja_id` do
operador LOJA é lido do banco em cada request; nunca vem de query/body.

### 3.2 servico-pedidos

| Atributo | Detalhe |
|---|---|
| **Linguagem/framework** | Python 3.12 + FastAPI |
| **Porta** | 8000 (HTTP; 2 réplicas no overlay; borda faz o proxy) |
| **Banco** | `pedidos_db` (PostgreSQL) |
| **Integrações** | gRPC Estoque; SQS de comandos/eventos/auditoria; Redis para SSE |
| **Responsabilidade** | Pedidos REST, sincronização offline, cotas Escrow, comando assíncrono, SSE e publicação de eventos |

**Endpoints principais:**

```text
POST   /pedidos                     → criação síncrona (reserva gRPC)
POST   /pedidos/async               → 202 Accepted; publica comando SQS
GET    /pedidos/{id}                → consulta pedido
GET    /pedidos/{id}/eventos        → SSE de status (Redis + polling fallback)
GET    /pedidos?limit=&offset=      → lista pedidos; usa a réplica se configurada
PATCH  /pedidos/{id}/cancelar       → cancela e libera reserva
POST   /pedidos/sincronizar-offline → lote offline idempotente (Escrow)
GET    /produtos                    → catálogo do tenant
POST   /estoque/cotas/alocar        → aloca cota local
GET    /estoque/cotas/{terminal_id} → consulta cotas
POST   /estoque/cotas/devolver      → devolução parcial/total
GET    /admin/barracas/{id}/cotas   → cotas presas (ADMIN)
POST   /admin/.../cotas/.../revogar → revogação administrativa
```

**Fluxo síncrono:** valida JWT localmente, confirma autorização do tenant,
chama `CheckAndReserve` via gRPC, persiste o pedido e publica `PedidoCriado`.
**Fluxo assíncrono:** valida o JWT/catálogo, deriva um `pedido_id` idempotente,
publica `CriarPedido` na fila de comandos e responde `202` com `status_url` e
`eventos_url`; o worker consome a fila, reserva no estoque, atualiza o status e
publica o evento para notificações/auditoria. O SSE consulta o histórico
compartilhado em Redis, então uma conexão pode chegar a outra réplica.

O preço e o total são recalculados com o catálogo autoritativo; o `Idempotency-Key`
não pode criar duas reservas para o mesmo pedido.

### 3.3 servico-estoque

| Atributo | Detalhe |
|---|---|
| **Linguagem/framework** | Python 3.12 + grpcio; FastAPI somente para health |
| **Porta** | 50051 (gRPC) e 8002 (health; loopback na borda) |
| **Banco** | `estoque_db` (PostgreSQL) |
| **Lock** | Redis 7 (`SET NX EX` + lease + compare-and-delete) |
| **Responsabilidade** | Reserva, liberação, catálogo/estoque, Escrow por terminal e reestoque |

**Procedimentos gRPC (`shared-protos/estoque.proto`):**

```text
CheckAndReserve
ReleaseReserva
ConsultarItem
AlocarCotaTerminal
ConfirmarConsumoCota
DevolverOuRevogarCota
ListarCotasBarraca
Reestocar
```

O lock é `lock:estoque:{barraca_id}:{item_id}`; a reserva usa UPDATE condicional
com `quantidade_disponivel >= :quantidade`, ledger `movimentacoes` idempotente e
reconferência de posse antes do `COMMIT`. O `Reestocar` é chamado por gRPC pelo
`servico-pedidos`; a rota HTTP de diagnóstico não é o caminho de negócio.

**Modelo de dados (`estoque_db`):**

```text
itens (id UUID PK, barraca_id UUID NOT NULL, nome, descricao, preco,
       quantidade_disponivel INT CHECK >= 0, quantidade_reservada INT CHECK >= 0,
       atualizado_em TIMESTAMPTZ)
movimentacoes (id UUID PK, barraca_id UUID NOT NULL, item_id UUID FK,
               tipo, quantidade INT, pedido_id UUID, criado_em TIMESTAMPTZ,
               UNIQUE (pedido_id, item_id, tipo))
cotas_terminais (id UUID PK, barraca_id UUID NOT NULL, item_id UUID FK,
                 terminal_id UUID NOT NULL, quantidade_alocada INT CHECK >= 0,
                 expira_em TIMESTAMPTZ, atualizado_em TIMESTAMPTZ,
                 UNIQUE (barraca_id, item_id, terminal_id))
```

### 3.4 servico-notificacoes

| Atributo | Detalhe |
|---|---|
| **Linguagem/framework** | Python 3.12 + FastAPI + consumidor SQS |
| **Porta** | 8003 (diagnóstico; loopback na borda) |
| **Consumo** | `caixanamao-pedidos-criados`, `caixanamao-estoque-atualizado` e DLQs |
| **Responsabilidade** | Consumir eventos pós-commit e entregar canais sem bloquear a venda |

A idempotência é reivindicada antes do efeito externo; mensagens inválidas vão
para a DLQ após o limite de recebimentos. O consumidor não participa do commit
da venda: uma indisponibilidade de SQS/notificações não desfaz um pedido.

A auditoria é um consumidor separado, no `servico-autenticacao`: o worker da
fila `caixanamao-auditoria-eventos` grava `audit_logs` de forma idempotente por
`event_id` e expõe o estado em `/health` (`auditoria_sqs`).

---

## 4. Comunicação entre Serviços

### 4.1 REST (externa)

- HTTP/1.1 + JSON; JWT Bearer no `Authorization`; `X-Correlation-ID`,
  `X-Request-ID` e `X-Instance-ID` são propagados.
- O PWA usa a mesma origem HTTPS da borda; não acessa portas internas dos
  backends em produção.
- Rotas de autenticação e pedidos são proxies da borda; o API Gateway HTTPS é
  uma alternativa de nuvem.

### 4.2 gRPC (interna)

- HTTP/2 + Protobuf; contrato em `shared-protos/estoque.proto`.
- O cliente do `servico-pedidos` usa
  `dns:///servico-estoque:50051` + `grpc.lb_policy_name=round_robin`, permitindo
  distribuir chamadas entre as réplicas.
- O canal interno é `insecure_channel` dentro da rede do Compose; TLS interno
  não faz parte desta entrega (ver limitações).

### 4.3 Mensageria SQS

| Fila | Produtor | Consumidor | Uso |
|---|---|---|---|
| `caixanamao-comandos-pedidos` | `servico-pedidos` (`POST /pedidos/async`) | worker do `servico-pedidos` | criação assíncrona com *competing consumers* |
| `caixanamao-pedidos-criados` | `servico-pedidos` | `servico-notificacoes` | evento de pedido criado |
| `caixanamao-estoque-atualizado` | `servico-estoque` | `servico-notificacoes` | evento de estoque alterado |
| `caixanamao-auditoria-eventos` | `servico-pedidos` e `servico-estoque` | worker do `servico-autenticacao` | gravação assíncrona de auditoria |

Todas são Standard, com retenção de 4 dias, `maxReceiveCount=3` e DLQ. O
contrato é *at-least-once*: os consumidores precisam de idempotência. Em
desenvolvimento, o LocalStack (`--profile localstack`) cria as filas; em
homologação/produção usa-se AWS SQS real.

### 4.4 SSE e rastreabilidade

O SSE de `GET /pedidos/{id}/eventos` lê o histórico publicado em Redis e faz
fallback para polling; o status final `CONFIRMADO`/`FALHOU` é compartilhado
entre réplicas. A cadeia de correlação continua em HTTP, gRPC e SQS
(`correlation_id`/`request_id`, ADR-006).

---

## 5. Dados e Persistência

### 5.1 PostgreSQL — primário e réplica

O cluster PostgreSQL 16 mantém três databases lógicos (`pedidos_db`,
`estoque_db`, `autenticacao_db`) com credenciais separadas. O primário recebe
todas as escritas; o `postgres-replica` é um hot standby alimentado por WAL
streaming assíncrono.

**Roteamento de leitura (Sprint 6):**

- `servico-pedidos`: `GET /pedidos` usa `get_read_db` quando
  `DATABASE_READ_URL` está definida;
- `servico-autenticacao`: `GET /audit/acoes` usa `get_read_session`;
- login, refresh, criação/reserva, cancelamento e qualquer mutação usam o
  primário;
- URL vazia mantém o comportamento antigo (primário). Se a réplica estiver
  configurada e cair, a leitura falha; **não há fallback automático** para o
  primário nesta entrega.

A réplica é assíncrona: leituras podem estar defasadas. Por isso ela é usada
apenas em listagens/auditoria tolerantes a lag; a consistência da reserva não
depende dela.

### 5.2 Redis 7

Redis não é banco de negócio. Ele sustenta:

- locks distribuídos do estoque (`noeviction`, lease e liberação atômica);
- claims de idempotência do consumidor de notificações;
- histórico compartilhado do SSE/eventos de pedido entre réplicas.

---

## 6. Autenticação, RBAC e Hierarquia

**Papéis:**

| Papel | Escopo |
|---|---|
| `ADMIN` | global: lojas, barracas, auditoria global e suporte |
| `LOJA` | somente o próprio `loja_id`: barracas, operadores e auditoria da loja |
| `BARRACA` | somente o próprio `barraca_id`: PDV, cotas e auditoria da barraca |

O JWT HS256 carrega `sub`, `role`, `barraca_id`, `loja_id` (quando aplicável) e
`jti`. O token é validado localmente nos serviços, mas o estado de
usuário/barraca/loja é reconsultado no banco a cada request — desativar uma
loja ou barraca passa a valer imediatamente. O backend revoga refresh tokens de
LOJA e de todas as BARRACAs da loja em um `UPDATE` em lote quando a loja é
desativada; os tokens antigos não voltam a valer após uma reativação.

OAuth 2.0 Authorization Code + PKCE (`S256`) é suportado para Google/GitHub; o
`state` é persistido e consumido uma única vez, e o `client_secret` permanece no
servidor. A trilha `audit_logs` é append-only por listeners e trigger; a consulta
aplica o escopo do tenant no servidor.

---

## 7. Infraestrutura e Orquestração

### 7.1 Imagens e topologias

Cada serviço tem seu próprio Dockerfile. Os arquivos Compose são combinados:

| Arquivo | Papel |
|---|---|
| `docker-compose.yml` | stack base: Postgres/réplica, Redis, quatro serviços, PWA |
| `docker-compose.replicas.yml` | 2 réplicas por serviço, jobs de migration, sem portas públicas, tuning `t3.micro` |
| `docker-compose.tls.yml` | `edge-tls` :8080/:8443, PWA same-origin, backends em loopback |
| `docker-compose.homolog.yml` | portas de diagnóstico em loopback e SQS/auditoria de homologação |
| `docker-compose.demo.yml` | tokens/reestoque de demonstração; somente apresentação |
| `docker-compose.homolog.yml` + `tls` + `replicas` | topologia de homologação com borda e réplicas |

No overlay de réplicas, os serviços não publicam portas no host; o acesso
externo é exclusivamente pela borda. Os jobs `pedidos-migrate`,
`estoque-migrate` e `auth-migrate` rodam uma vez antes das réplicas, com
`RUN_MIGRATIONS=false` e `RUN_SEED_AUTH=false` nos serviços.

### 7.2 Portas e superfícies

| Componente | Porta publicada | Observação |
|---|---|---|
| `edge-tls` | 8080/8443 | redirect HTTPS + TLS; PWA e APIs |
| `frontend-pwa` | 8080 (base) / 8081 (homolog) | profile `standalone-pwa`; não sobe junto do edge |
| `servico-pedidos` | 8000 (loopback na borda) | 2 réplicas no overlay |
| `servico-autenticacao` | 8001 (loopback na borda) | 2 réplicas no overlay |
| `servico-estoque` | 50051 gRPC / 8002 health (loopback) | 2 réplicas |
| `servico-notificacoes` | 8003 (loopback) | 2 réplicas |
| `postgres` | 5432 (loopback no homolog) | primário |
| `postgres-replica` | 5433 (loopback) | hot standby |
| `redis` | 6379 (loopback no homolog) | lock/idempotência/SSE |
| `localstack` | 4566 (profile `localstack`) | SQS local |

### 7.3 Tuning para a `t3.micro`

O overlay de réplicas aplica `mem_limit: 160m` e `memswap_limit: 320m` aos
serviços, Uvicorn com `--workers 1`, pools de banco reduzidos, PostgreSQL com
`shared_buffers=48MB` e réplica com o mesmo perfil. O LocalStack fica em profile
para não consumir RAM na EC2. A memória real deve ser medida no runbook; os
valores são um orçamento, não uma garantia de folga em todos os cenários.

### 7.4 Borda HTTPS

O `edge-tls` usa nginx Alpine, `resolver 127.0.0.11 valid=10s` e upstreams por
variável para resolver as réplicas dinamicamente. Ele serve o PWA diretamente
do diretório `frontend-pwa` e faz proxy de `/auth`, `/pedidos`, `/eventos`,
`/produtos`, `/estoque` e `/audit`; HSTS, `nosniff`, `DENY` e referrer são
aplicados no server block. O redirect 8080 → 8443 usa `EDGE_HTTPS_PORT`.

---

## 8. Fluxos Operacionais da Sprint 6

### 8.1 Criação assíncrona

1. O PWA autenticado envia `POST /pedidos/async` com `Idempotency-Key`.
2. O `servico-pedidos` valida catálogo/tenant e publica `CriarPedido` na fila
   `caixanamao-comandos-pedidos`; responde `202` com URLs de status/eventos.
3. Um worker concorrente consome a fila, executa a reserva gRPC e publica o
   evento final.
4. O PWA acompanha por SSE (`/pedidos/{id}/eventos`) ou polling; o estado é
   compartilhado em Redis para funcionar em qualquer réplica.

O contrato é *at-least-once*; a idempotência por `pedido_id`/`Idempotency-Key`
é o que impede duplicidade de negócio.

### 8.2 Réplicas e failover de aplicação

O script `scripts/demo_sprint6.sh` verifica `X-Instance-ID` em `/health`,
derruba uma réplica de `servico-pedidos`, confirma que a borda continua
respondendo e restaura a réplica em um `trap EXIT`. O failover do PostgreSQL é
**manual** (ADR-007); o script não promove a réplica.

### 8.3 Auditoria assíncrona

`servico-pedidos` e `servico-estoque` publicam eventos na fila de auditoria. O
worker do `servico-autenticacao` valida o envelope (`event_id`, payload),
grava `audit_logs` e só então dá ACK; reentrega vira `DUPLICADO`. O health do
auth expõe `auditoria_sqs` para provar que o worker está ativo.

---

## 9. Riscos e Limitações Declaradas

| Risco/limitação | Impacto | Mitigação/estado |
|---|---|---|
| Réplica de leitura indisponível | listagens/auditoria podem falhar | não há fallback automático; manter réplica saudável ou remover `DATABASE_READ_URL` |
| Failover do PostgreSQL | indisponibilidade até promoção | promoção manual documentada em `replicacao-postgres.md` |
| SQS Standard | entrega duplicada/ordem não garantida | idempotência por `pedido_id`/`event_id`, DLQ |
| Redis indisponível | lock/SSE/idempotência falham | lock falha fechado; SQS e banco preservam o negócio |
| Réplica defasada | leitura desatualizada | somente listagens/auditoria; escritas e saldo no primário |
| Canal gRPC interno | sem TLS/mTLS | rede isolada do Compose; TLS interno é trabalho futuro |
| Duas réplicas na `t3.micro` | pressão de RAM | tuning, `--workers 1`, profile do LocalStack e evidência de `docker stats` |
| Sem exactly-once ponta a ponta | eventos/consumidores podem repetir | contrato at-least-once explícito e chaves de idempotência |

---

## 10. Roadmap v2

A Sprint 6 entregou a hierarquia de três níveis, CI, mensageria de entrada,
réplicas de aplicação, leitura na réplica e auditoria SQS. Continuam como
trabalho futuro: RDS/ElastiCache gerenciados, ALB/ASG com estado realmente
desacoplado, TLS interno/mTLS, failover automático de banco, exactly-once e
observabilidade de produção. O roadmap detalhado está em
[`roadmap-v2.md`](roadmap-v2.md) e na issue #73.

## 11. Glossário

| Termo | Definição |
|---|---|
| **ADR** | Architecture Decision Record |
| **DLQ** | Dead Letter Queue: destino de mensagens que excederam as tentativas |
| **Escrow** | Cota local pré-alocada para um terminal, consumida offline |
| **gRPC** | RPC binário sobre HTTP/2 + Protobuf |
| **JWT** | Token assinado com claims de identidade/RBAC |
| **PWA** | Progressive Web App offline-first |
| **SQS** | Fila gerenciada da AWS; Standard neste projeto |
| **SSE** | Server-Sent Events usado no acompanhamento de pedidos |
| **WAL** | Write-Ahead Log do PostgreSQL, base da replicação streaming |
