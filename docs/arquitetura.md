# Documento de Definição e Planejamento da Arquitetura

> **Projeto:** CaixaNaMao  
> **Sprint:** 1  
> **Autor:** c4rlosfb  
> **Status:** Aprovado  
> **Última atualização:** 2026-10-22

---

## 1. Visão Geral

O **CaixaNaMao** é uma plataforma distribuída para auxiliar vendedores ambulantes no
gerenciamento de estoque e processamento de pedidos em tempo real. Terminais móveis de
múltiplos vendedores se comunicam com o sistema de forma concorrente; a arquitetura
deve garantir que dois vendedores nunca consigam confirmar a venda do mesmo item esgotado.

### Requisitos Não-Funcionais Determinantes

| Requisito | Meta |
|---|---|
| Consistência de estoque | Forte (sem venda dupla de item único) |
| Disponibilidade | Alta — tolerância a falha parcial de um serviço |
| Latência interna (serviço → serviço) | < 50 ms (gRPC) |
| Latência da API externa | < 200 ms (p95) |
| Escalabilidade | Horizontal por microsserviço independente |

---

## 2. Diagrama de Componentes

```mermaid
graph TB
    subgraph Clientes["Clientes (Terminais Móveis)"]
        A[Terminal Vendedor A]
        B[Terminal Vendedor B]
    end

    subgraph API["Camada de API REST (HTTP/JSON)"]
        GW[Ponto de Entrada\nservico-pedidos :8000]
    end

    subgraph Auth["servico-autenticacao\n:8001"]
        AU[Auth Handler\nJWT Issue & Validate]
    end

    subgraph Pedidos["servico-pedidos\n:8000"]
        PH[Pedido Handler]
        PC[gRPC Client\nEstoque]
    end

    subgraph Estoque["servico-estoque\n:50051 gRPC"]
        EH[Estoque Handler]
        EL[Redis Lock\nManager]
    end

    subgraph Dados["Infraestrutura de Dados"]
        PG[(PostgreSQL 16\nPrimário)]
        PGR[(PostgreSQL 16\nRéplica hot standby)]
        RD[(Redis 7\nDistributed Lock)]
        SQS[[AWS SQS\nFila de Eventos]]
    end

    subgraph DB["Databases Lógicos"]
        PDB[(pedidos_db)]
        EDB[(estoque_db)]
        ADB[(autenticacao_db)]
    end

    A --> |HTTPS REST :8000| GW
    B --> |HTTPS REST :8000| GW
    A --> |HTTPS REST :8001\nauth direto| AU
    B --> |HTTPS REST :8001\nauth direto| AU
    GW --> PH
    PH -->|gRPC CheckAndReserve| EH
    EH -->|SET NX EX| EL
    EL --> RD
    EH --> EDB
    PH --> PDB
    AU --> ADB
    PDB --> PG
    EDB --> PG
    ADB --> PG
    PG -->|WAL streaming\nslot caixanamao_replica| PGR
    PH -->|Publica evento\nPedidoCriado| SQS
    EH -->|Publica evento\nEstoqueAtualizado| SQS
```

---

## 3. Microsserviços

### 3.1 servico-autenticacao

| Atributo | Detalhe |
|---|---|
| **Linguagem** | Python 3.12 |
| **Framework** | FastAPI |
| **Porta** | 8001 (HTTP) |
| **Banco** | `autenticacao_db` (PostgreSQL) |
| **Responsabilidade** | Cadastro de usuários, emissão e validação de tokens JWT |

**Endpoints principais:**

```
POST /auth/register   → cadastra novo vendedor
POST /auth/login      → autentica e devolve JWT (access + refresh token)
POST /auth/refresh    → renova access token via refresh token
POST /auth/validate   → introspecção/revogação de token (uso futuro — Sprint 4+; validação no caminho crítico é local via HS256)
```

**Modelo de dados (`autenticacao_db`):**

```
usuarios (id UUID PK, nome TEXT, email TEXT UNIQUE, senha_hash TEXT,
          criado_em TIMESTAMPTZ, ativo BOOLEAN)
refresh_tokens (id UUID PK, usuario_id UUID FK, token_hash TEXT UNIQUE,
                expira_em TIMESTAMPTZ, revogado BOOLEAN)
```

---

### 3.2 servico-pedidos

| Atributo | Detalhe |
|---|---|
| **Linguagem** | Python 3.12 |
| **Framework** | FastAPI |
| **Porta** | 8000 (HTTP) — ponto de entrada externo |
| **Banco** | `pedidos_db` (PostgreSQL) |
| **Responsabilidade** | Criação, consulta e atualização de pedidos; coordena reserva de estoque via gRPC |

**Endpoints principais:**

```text
POST   /pedidos            → cria pedido (dispara reserva de estoque; aceita o header Idempotency-Key)
GET    /pedidos/{id}       → consulta pedido por ID
GET    /pedidos?limit=&offset= → lista os pedidos do vendedor autenticado
PATCH  /pedidos/{id}/cancelar → cancela pedido (libera estoque)
```

> **Autoria do filtro:** a listagem é sempre filtrada pelo `vendedor_id` extraído do JWT
> (nunca por um parâmetro de query) — um vendedor não enxerga pedidos de outro. O
> `vendedor_id` do token é também a chave de idempotência usada nas chamadas gRPC ao
> `servico-estoque`. Paginação: `limit` (1..100, padrão 20) e `offset` (padrão 0).

**Fluxo de criação de pedido (happy path):**

```
1. Recebe requisição REST com JWT do terminal
2. Valida JWT **localmente** (HS256 com segredo compartilhado via variável de ambiente) — sem chamada de rede ao servico-autenticacao no caminho crítico
3. Chama servico-estoque via gRPC: CheckAndReserve(item_id, quantidade)
4. Se reserva OK → persiste pedido com status CONFIRMADO em pedidos_db
5. Publica evento PedidoCriado na fila SQS
6. Retorna 201 com o pedido criado
```

**Modelo de dados (`pedidos_db`):**

```
pedidos (id UUID PK, vendedor_id UUID, status TEXT, total NUMERIC,
         criado_em TIMESTAMPTZ, atualizado_em TIMESTAMPTZ)
itens_pedido (id UUID PK, pedido_id UUID FK, item_id UUID,
              quantidade INT, preco_unitario NUMERIC)
```

---

### 3.3 servico-estoque

| Atributo | Detalhe |
|---|---|
| **Linguagem** | Python 3.12 |
| **Framework** | gRPC (grpcio) + FastAPI para health check |
| **Porta** | 50051 (gRPC) / 8002 (HTTP health) |
| **Banco** | `estoque_db` (PostgreSQL) |
| **Lock** | Redis 7 (`SET NX EX` — lock atômico com TTL) |
| **Responsabilidade** | Gerenciar inventário com garantia de exclusão mútua na reserva |

**Procedimentos gRPC (contrato em `shared-protos/estoque.proto`):**

```protobuf
service EstoqueService {
  rpc CheckAndReserve (ReservaRequest)  returns (ReservaResponse);
  rpc ReleaseReserva  (ReleaseRequest)  returns (ReleaseResponse);
  rpc ConsultarItem   (ItemRequest)     returns (ItemResponse);
}
```

**Fluxo de reserva com exclusão mútua:**

```
1. Recebe CheckAndReserve(item_id, quantidade, pedido_id, request_uuid)
   — pedido_id gerado pelo servico-pedidos antes da chamada gRPC (ver contrato em shared-protos/estoque.proto)
2. Tenta adquirir Redis Lock (atômico): SET lock:estoque:{item_id} {request_uuid} NX EX 5
3. Se lock não adquirido → retorna ESTOQUE_BLOQUEADO (cliente faz retry)
4. Dentro do lock — com o lease renovado a cada TTL/3 (`PEXPIRE` via Lua, só pelo dono):
   a. UPDATE condicional em estoque_db (sem SELECT FOR UPDATE):
      UPDATE itens
         SET quantidade_disponivel = quantidade_disponivel - :quantidade,
             quantidade_reservada  = quantidade_reservada  + :quantidade
       WHERE id = :item_id AND quantidade_disponivel >= :quantidade
      RETURNING *;
      se nenhuma linha for afetada (saldo insuficiente ou item inexistente),
      faz rollback e retorna ESTOQUE_INSUFICIENTE / ITEM_NAO_ENCONTRADO
   b. Insere a linha em movimentacoes (tipo='RESERVA', pedido_id, quantidade)
      e faz flush: UPDATE + INSERT seguem pendentes, ainda sem COMMIT
   c. Reconfere a posse do lock antes do COMMIT; se o lease foi perdido,
      descarta a transação (rollback) e retorna ESTOQUE_BLOQUEADO
   d. COMMIT da transação
5. Libera lock via Lua (atômico — verifica ownership antes de DEL):
   if redis.call('GET', KEYS[1]) == ARGV[1] then
     return redis.call('DEL', KEYS[1])
   end
6. Retorna resultado
```

> Modelo de consistência e detalhamento do algoritmo — renovação de lease, reconferência de
> posse antes do `COMMIT`, cenários de falha e limitações conhecidas:
> [`docs/consistencia-exclusao-mutua.md`](consistencia-exclusao-mutua.md).

**Modelo de dados (`estoque_db` — migrations Alembic `0001` + `0002`):**

```
itens (id UUID PK, barraca_id UUID NOT NULL, nome TEXT, descricao TEXT, preco NUMERIC,
       quantidade_disponivel INT CHECK >= 0, quantidade_reservada INT CHECK >= 0,
       atualizado_em TIMESTAMPTZ)
       índice idx_itens_barraca_id (barraca_id, id)

movimentacoes (id UUID PK, barraca_id UUID NOT NULL, item_id UUID FK -> itens(id),
               tipo TEXT, quantidade INT, pedido_id UUID, criado_em TIMESTAMPTZ)
               UNIQUE (pedido_id, item_id, tipo)   -- idempotência do ledger
               índice ix_movimentacoes_barraca_id (barraca_id)

cotas_terminais (id UUID PK, barraca_id UUID NOT NULL,
                 item_id UUID FK -> itens(id), terminal_id UUID NOT NULL,
                 quantidade_alocada INT NOT NULL CHECK >= 0,
                 expira_em TIMESTAMPTZ NOT NULL,
                 atualizado_em TIMESTAMPTZ NOT NULL DEFAULT NOW())
                 UNIQUE (barraca_id, item_id, terminal_id)  -- UPSERT de cota
                 índice ix_cotas_terminais_barraca_terminal (barraca_id, terminal_id)
                 índice ix_cotas_terminais_expira_em (expira_em)
```

> Multi-tenancy (ADR-008 / issue #50): `barraca_id` é obrigatório em `itens` e
> `movimentacoes`; toda query do repositório filtra pelo tenant. `cotas_terminais`
> implementa o escrow local por terminal do ADR-009 (issue #51 consome a tabela).
> As migrations rodam no startup do container (`RUN_MIGRATIONS=true`) e são
> replicadas via WAL streaming para a `postgres-replica` (ADR-007).

---

## 4. Comunicação entre Serviços

### 4.1 REST (externa — clientes → sistema)

- Protocolo: HTTP/1.1 + JSON
- Autenticação: Bearer JWT no header `Authorization`
- Rotas de autenticação (registro, login, refresh) são acessadas diretamente em `servico-autenticacao` (porta 8001)
- Rotas de negócio (pedidos) são acessadas em `servico-pedidos` (porta 8000)
- O `servico-pedidos` **valida o JWT localmente** (HS256 com segredo compartilhado via variável de ambiente) — sem chamada de rede ao `servico-autenticacao` no caminho crítico

> **Nota:** Não existe API Gateway até a Sprint 4 (#15). Até lá, os terminais conectam-se diretamente às portas 8000 e 8001.

### 4.2 gRPC (interna — serviço → serviço)

- Protocolo: HTTP/2 + Protocol Buffers (binário)
- Adotado para a chamada crítica `Pedidos → Estoque` por latência e tipagem forte
- Contratos centralizados em `/shared-protos/*.proto`
- Geração de stubs: `python -m grpc_tools.protoc` no pipeline de build de cada serviço

### 4.3 Mensageria Assíncrona — AWS SQS

- Usada para eventos não-críticos que não precisam de resposta síncrona
- Filas previstas:

| Fila | Produtor | Consumidor futuro |
|---|---|---|
| `caixanamao-pedidos-criados` | servico-pedidos | Notificações, Analytics |
| `caixanamao-estoque-atualizado` | servico-estoque | Relatórios, Alertas de reposição |

### 4.4 Rastreabilidade Distribuída e Padrão UUID (ADR-006)

Para viabilizar a rastreabilidade transversal entre serviços e simplificar a correlação
em logs distribuídos, o sistema adota um padrão de identificação baseado em UUID (RFC 4122 v4):

1. **Par de Identificadores:**
   - `correlation_id`: identifica o ciclo de vida completo da transação distribuída
     (compartilhado entre cliente, `servico-pedidos`, `servico-estoque` e filas SQS);
   - `request_id`: identifica a requisição ou salto específico no nó em execução.

2. **Propagação Multi-Protocolo:**
   - **HTTP/REST**: cabeçalhos `X-Correlation-ID` e `X-Request-ID` recebidos, validados e
     devolvidos nas respostas (com exposição no CORS via `expose_headers`);
   - **gRPC**: propagação automática como metadados HTTP/2 (`x-correlation-id` e `x-request-id`)
     no cliente (`EstoqueClient`) e captura no servidor via `CorrelationServerInterceptor`;
   - **AWS SQS**: injeção de `correlation_id` e `request_id` tanto no envelope JSON quanto nos
     `MessageAttributes` das mensagens para roteamento/auditoria rápida.

3. **Formato Unificado de Logs:**
   Todas as mensagens emitidas nos microsserviços passam por `CorrelationLogFilter`, sendo
   enriquecidas com os identificadores do contexto assíncrono:
   ```text
   %(levelname)s | %(name)s | [corr=%(correlation_id)s req=%(request_id)s] | %(message)s
   ```

---

## 5. Modelo de Dados e Persistência

### 5.1 PostgreSQL — Cluster Único com Primário e Réplica Hot Standby

Um cluster PostgreSQL 16 com **primário e réplica física (hot standby)** hospeda os três
databases lógicos independentes. Cada microsserviço conecta-se **somente ao seu próprio
database** no primário, via string de conexão dedicada e usuário com permissões restritas
(GRANT mínimo).

```
postgresql://
  pedidos_user:***@postgres:5432/pedidos_db       → servico-pedidos
  estoque_user:***@postgres:5432/estoque_db       → servico-estoque
  auth_user:***@postgres:5432/autenticacao_db     → servico-autenticacao

  postgres-replica:5432                           → cópia física (somente leitura)
```

Essa abordagem:
- Mantém **isolamento lógico** exigido pelo padrão de microsserviços
- Poupa a configuração de 3 servidores distintos (Sprint 1)
- Entrega a **replicação física** planejada para a Sprint 3: streaming assíncrono com slot
  físico, `hot_standby_feedback` e promoção manual (ADR-007)
- Mantém **todas as escritas no primário**, preservando a consistência forte do estoque;
  a réplica é read-only e serve leitura/diagnóstico, sem roteamento de leitura pelos
  serviços nesta Sprint

> Detalhes de configuração, validação e runbook de promoção/re-clone:
> [`docs/replicacao-postgres.md`](replicacao-postgres.md).

### 5.2 Redis 7 — Distributed Lock

Usado exclusivamente como mecanismo de exclusão mútua transiente.
**Não é banco de dados persistente** — dados de negócio não são armazenados no Redis.

---

## 6. Estratégia de Autenticação

```
Terminal                servico-pedidos           servico-autenticacao
   |                          |                           |
   |-- POST /auth/login ------------------------------>  |
   |<------ { access_token, refresh_token } -----------  |
   |                          |                           |
   |-- POST /pedidos (JWT) -> |                           |
   |                          | valida JWT localmente     |
   |                          | (HS256, sem chamada HTTP) |
   |                          |                           |
   |                    (processa pedido)                 |
```

- Tokens JWT com expiração curta (15 min para access, 7 dias para refresh)
- Algoritmo: **HS256** com segredo compartilhado via variável de ambiente `JWT_SECRET`
- Validação **local** no `servico-pedidos` — sem chamada de rede ao `servico-autenticacao` no caminho crítico (decisão de latência — ver ADR-001)
- `POST /auth/validate` reservado para introspecção/revogação futura (Sprint 4+)
- Stateless: nenhum estado de sessão no `servico-pedidos`

> **Nota de infraestrutura:** o API Gateway HTTP API **HTTPS** foi entregue na Sprint 4 (#15 — ver `docs/api-gateway-aws.md`) e expõe `/auth` e as rotas de pedidos em `https://<api-id>.execute-api.us-east-1.amazonaws.com`. Alternativamente, a **borda Nginx TLS** (§7.3) serve o PWA e as APIs na mesma origem `https://<host>:8443`, sem depender do API Gateway.

---

## 7. Infraestrutura e Orquestração

### 7.1 Docker

Cada microsserviço possui seu próprio `Dockerfile` (imagem Python slim).
Nenhuma dependência de runtime é compartilhada entre containers.

### 7.2 docker-compose (ambiente local / desenvolvimento)

```yaml
# Serviços de infraestrutura:
postgres:16          → porta 5432 (primário)
postgres-replica     → porta 5433 (hot standby; imagem postgres:16)
replicacao-init      → one-shot: cria papel replicator + slot físico
redis:7              → porta 6379

# Microsserviços:
servico-autenticacao  → porta 8001
servico-pedidos       → porta 8000
servico-estoque       → portas 8002 (HTTP) e 50051 (gRPC)
```

Variáveis sensíveis (senhas, segredos JWT) são injetadas via arquivo `.env`
**não versionado** (listado no `.gitignore`).

### 7.3 Borda HTTPS e Contexto Seguro do PWA (Sprint 4 — Issue #18)

| Camada | Terminação TLS | Como |
| :--- | :--- | :--- |
| APIs em nuvem | AWS API Gateway (HTTP API) | TLS gerenciado `*.execute-api.us-east-1.amazonaws.com`; CORS e throttling no stage (`docs/api-gateway-aws.md`) |
| PWA + APIs autocontidas | Nginx Alpine (`docker-compose.tls.yml`) | TLS 1.2/1.3 na porta 8443, redirect 301 na 8080, HSTS/nosniff/DENY; backends recolhidos para `127.0.0.1` |

Requisitos atendidos:

- **Contexto Seguro:** o PWA é servido por HTTPS — `window.isSecureContext === true` e o Service Worker registra fora de `localhost` (ADR-009);
- **Sem Mixed Content:** página e API compartilham a origem `https://<host>:8443`; o cliente (`frontend-pwa/js/db.js`) usa a própria origem quando a página é HTTPS;
- **Criptografia em trânsito:** TLS ≥ 1.2 (1.3 quando o cliente oferece) para login/JWT, cotas e lote de sincronização offline;
- **Certificados:** autoassinado/`mkcert` em homologação (`scripts/gerar_certificado_tls.sh`, pasta gitignored) e TLS gerenciado em nuvem; o IP efêmero do AWS Academy inviabiliza Let's Encrypt direto na instância.

Procedimento operacional e evidências: [`docs/deploy-aws.md`](./deploy-aws.md) §7.

---

## 8. Riscos e Mitigações

| Risco | Probabilidade | Impacto | Mitigação |
|---|---|---|---|
| Lock Redis expirar antes da transação terminar | Baixa | Alto | TTL conservador (5s); monitorar latência do PostgreSQL |
| Partição de rede entre Pedidos e Estoque | Média | Alto | Circuit Breaker (Sprint 4) + retry com backoff exponencial |
| Gargalo no primário PostgreSQL | Baixa | Médio | Réplica hot standby para leitura/continuidade (ADR-007); escritas seguem no primário |
| Perda do primário PostgreSQL | Baixa | Alto | Promoção manual da réplica documentada em `docs/replicacao-postgres.md` §7.1; sem failover automático |
| Réplica defasada / RPO > 0 | Média | Médio | Streaming assíncrono monitorado por `pg_stat_replication`; escritas críticas sempre no primário |
| SQS indisponível | Baixa | Baixo | Eventos são não-críticos; sistema continua operando sem eles |
| Divergência de schema entre serviços | Média | Médio | Migrations independentes por serviço (Alembic) |

---

## 9. Glossário

| Termo | Definição |
|---|---|
| **gRPC** | Framework RPC de alta performance usando HTTP/2 e Protocol Buffers |
| **JWT** | JSON Web Token — padrão para tokens de autenticação stateless |
| **Redis Lock** | Mecanismo de exclusão mútua distribuída usando comandos atômicos do Redis |
| **SQS** | Amazon Simple Queue Service — fila de mensagens gerenciada |
| **ADR** | Architecture Decision Record — registro formal de uma decisão arquitetural |
| **Circuit Breaker** | Padrão que interrompe chamadas a um serviço instável para evitar falhas em cascata |
