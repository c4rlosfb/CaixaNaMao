# Roadmap de Evolução — CaixaNaMão v2 (Production-Ready SaaS)

> **Status:** Em andamento — **Fase 0 concluída na Sprint 6**; Fases 1, 2 e 3 parcialmente entregues.
> **Issues relacionadas:** #73 (roadmap), ADR-012 a ADR-015 em [`decisoes-tecnicas.md`](decisoes-tecnicas.md).
> **Base atual:** v1 + entregas da Sprint 6 documentadas em [`arquitetura.md`](arquitetura.md) e
> [`relatorio-tecnico-final.md`](relatorio-tecnico-final.md).

Este documento registra a evolução do CaixaNaMão para uma plataforma SaaS
multi-organização. Os itens entregues e validados na **Sprint 6** estão marcados
como concluídos (`[x]`) com suas respectivas referências de issue/PR; os itens
pendentes (`[ ]`) permanecem como trabalho futuro de produção comercial.

## 1. Objetivo e não-objetivos

A v2 transforma a operação de uma barraca em uma operação de várias lojas
(organizações), com autoatendimento, isolamento por loja, CI/CD, TLS na porta
padrão e infraestrutura desacoplada.

**Entregue na Sprint 6:** fundação completa de multi-tenancy em 3 níveis
(`ADMIN → LOJA → BARRACA`), pipeline CI no GitHub Actions, AWS SQS nativo com
IAM Role na EC2, réplicas horizontais com balanceamento dinâmico, leitura na
`postgres-replica` e painel gerencial da `LOJA` no PWA.

**Permanece fora do escopo acadêmico (produção comercial futura):** gestão de
operadores OAuth por barraca, CRUD completo de catálogo/preços via gRPC,
certificado público CA na porta `443`, serviços gerenciados AWS
(RDS Multi-AZ / ElastiCache / ALB / ECS Fargate) e *branch protection* formal.

## 2. Arquitetura alvo

```text
ADMIN (plataforma)                         acesso global, lojas e suporte
  └── LOJA / ORGANIZAÇÃO (loja_id)        barracas, produtos/faturamento e auditoria da loja
        └── BARRACA (barraca_id)          PDV online (SQS/SSE) / offline (Escrow) e cotas
```

| Papel | Escopo | Operação atual (Sprint 6) e alvo v2 |
|---|---|---|
| `ADMIN` | global | criar/desativar lojas (`/auth/admin/lojas`), gestão global de barracas (com vínculo por loja), Escrow Recovery e auditoria global *(v2: mover operadores OAuth)* |
| `LOJA` | próprio `loja_id` | CRUD de barracas (`/auth/loja/barracas`), painel Produtos & Faturamento via `postgres-replica` e auditoria da loja *(v2: operadores OAuth, CRUD de catálogo e Escrow Recovery)* |
| `BARRACA` | próprio `barraca_id` | venda online (`202 Accepted` + SSE) / offline (Escrow), alocação/devolução seletiva de cotas e auditoria da barraca |

Invariantes preservadas na migração:

- `barraca_id` continua sendo a fronteira de estoque, cotas e RBAC operacional.
- `loja_id` é a fronteira de administração; uma loja nunca vê barracas, produtos,
  pedidos ou auditoria de outra (`403 Forbidden`).
- O JWT carrega `loja_id` para `LOJA` e `BARRACA`, mantendo `ADMIN` e tokens v1
  retrocompatíveis.
- O Redis Lock usa `lock:estoque:{barraca_id}:{item_id}` e a chave de cotas
  continua isolada por `(barraca_id, item_id, terminal_id)`.
- Auditoria é append-only (trigger no PostgreSQL) e filtra por
  `barraca_id`/`loja_id` no servidor, nunca apenas no cliente.

## 3. Fases de entrega

### Fase 0 — Fundação de identidade e migração — **Concluída (Sprint 6)**

- [x] Migration reversível (`0003_hierarquia_lojas.py`): `lojas(id, nome, slug UNIQUE, ativa, criado_em)` e `barracas.loja_id UUID NOT NULL FK` (**#90 / PR #104**).
- [x] Backfill automático para os tenants canônicos já existentes sem deixar `loja_id` nulo (**#90 / PR #104**).
- [x] Claims `loja_id`, endpoints `/auth/admin/lojas` (com revogação em lote de sessões ao desativar loja) e `/auth/loja/barracas`, isolamento de `GET /audit/acoes` e testes de isolamento entre lojas (**#90 / PR #104**).
- [x] Seed idempotente + telas `LOJA` e aba **Gestão de Lojas** / coluna **Loja** no painel `ADMIN` do PWA (**#97 / PR #105**, **PR #110**, **PR #111**).

**Saída atingida:** duas lojas distintas operam na mesma instância da EC2 sem
leitura/escrita cruzada, e um JWT `LOJA` recebe `403` ao tentar consultar outra
loja ou rotas de `ADMIN`.

### Fase 1 — Operadores OAuth e catálogo da loja — **Parcialmente concluída**

- [x] Unificação do RPC `Reestocar` no `EstoqueService` gRPC e isolamento da porta HTTP `:8002` (**#91 / PR #101**).
- [x] Consulta gerencial `GET /produtos?barraca_id=...` (via gRPC no `servico-estoque`) e `GET /pedidos?barraca_id=...` (lendo da `postgres-replica`) com validação de escopo da loja (`403` cross-tenant) e painel **Produtos & Faturamento** com gráfico no PWA (**PR #113**).
- [ ] `GET/PATCH` de operadores OAuth com escopo `ADMIN`/`LOJA`, incluindo `PATCH /auth/.../usuarios/{id}/barraca`, revogação imediata de `refresh_tokens` e auditoria `OPERADOR_VINCULADO_BARRACA`.
- [ ] Convite *one-time* assinado com TTL para pré-vincular `(email, barraca_id)` no primeiro login OAuth.
- [ ] RPCs `CriarItem`, `AtualizarItem` e `AjustarEstoque` no `EstoqueService` gRPC + rotas REST `/loja/barracas/{barraca_id}/itens` com validação `loja_id`/`barraca_id`, lock distribuído e proteção da soma `cotas_terminais + quantidade_disponivel`.

**Saída pendente:** uma loja criar/editar seu catálogo e vincular operadores
OAuth diretamente pela interface sem tocar em outra loja.

### Fase 2 — Ciência operacional: CI/CD, TLS e observabilidade — **Parcialmente concluída**

- [x] Workflow GitHub Actions (`.github/workflows/ci.yml`) em `pull_request` e `push` para `dev`/`main`: `ruff check` + `pytest` dos quatro serviços, stubs gRPC, `node --input-type=module --check` + `node --test` do PWA, `bash -n` e `docker compose config` nas principais combinações de overlays (**#94 / PR #99**, testes PWA em **PR #105**).
- [ ] Evolução do CI: suíte `-m postgres` com serviços Postgres/Redis, testes de `oauth.js`/`db.js` com `fake-indexeddb`, `docker build` no CI e *branch protection* formal em `dev` e `main`.
- [ ] TLS na porta padrão `443` (sem certificado autoassinado):
  - **Opção A:** `certbot` DNS-01 no DuckDNS + `edge-tls` publicando `80/443` (`EDGE_HTTPS_PORT=443`);
  - **Opção B:** CloudFront + ACM para o PWA e API Gateway com domínio customizado.
- [ ] Métricas e SLOs consolidados (latência p95, taxa de 5xx, idade da fila SQS, locks expirados e saturação dos containers).

**Saída pendente:** PWA respondendo em `https://<domínio>/` (porta `443`) com
certificado CA confiável, sem exceção manual.

### Fase 3 — Alta disponibilidade real — **Parcialmente concluída**

- [x] **AWS SQS nativo sem LocalStack em homologação:** filas `caixanamao-comandos-pedidos`, `caixanamao-auditoria-eventos`, `caixanamao-pedidos-criados` e `caixanamao-estoque-atualizado` (+ DLQs) na AWS acessadas via IAM Role na EC2 (`caixanamao-ec2-sqs-role`) (**#95 / PR #103**, **#96 / PR #106**).
- [x] **Replicação horizontal na aplicação + Read-Replica ativa:** 2 réplicas por microsserviço (`docker-compose.replicas.yml`), Nginx DNS dinâmico (`resolver 127.0.0.11`), gRPC `round_robin`, Redis compartilhado para locks/idempotência/SSE e leituras (`GET /pedidos`, `GET /audit/acoes`) roteadas para `postgres-replica` (**#92**, **#93**, **#96**, **#108 / PR #109**).
- [ ] PostgreSQL em **Amazon RDS Multi-AZ** + *read replica* gerenciada com failover automático (retirando o banco containerizado da produção).
- [ ] Redis em **Amazon ElastiCache** (`noeviction`) e segredos em **Secrets Manager / SSM**.
- [ ] **ALB** com TLS ACM na frente de **Auto Scaling Group** stateless ou migração para **ECS Fargate**, com runbooks de restore e rotação de credenciais.

**Saída pendente:** substituição/escala automática de instâncias e failover de
banco sem intervenção manual nem perda de estado.

## 4. Estratégia de migração e compatibilidade

- A v1 continua sendo a referência de compatibilidade; novas colunas entram
  anuláveis, recebem backfill e só então viram `NOT NULL`.
- Nenhuma migration da v2 pode apagar dados de `pedidos`, `itens`,
  `cotas_terminais` ou `audit_logs` sem backup e janela de manutenção.
- O PWA evolui com *cache busting* explícito no `Service Worker` (`sw.js`) e
  paridade validada no Modo Demo Local (`node --test`).
- A auditoria carrega `loja_id` como contexto adicional; eventos antigos
  permanecem consultáveis pelo escopo `ADMIN`.
- O rollout segue por fase; itens pendentes só são marcados como concluídos após
  evidência executada em banco, navegador e CI reais.

## 5. Riscos e decisões pendentes

| Risco | Mitigação |
|---|---|
| Vazamento cross-loja em query/Redis/auditoria | testes negativos por tenant (`403`), escopo validado no servidor e revisão de segurança |
| Complexidade de migration em banco já semeado | migration reversível + backfill + ensaio em cópia de produção |
| Custo de RDS/ElastiCache/ALB fora do Free Tier | executar Fase 3 gerenciada com orçamento/alertas configurados na conta AWS |
| Certificado `443` depende de DNS/CA | opção B (ACM/CloudFront) ou DNS-01 (Let's Encrypt); sem certificado autoassinado |
| Cobertura parcial de PWA no CI | `node --test` já ativo no CI; expandir com `fake-indexeddb` e E2E na Fase 2 |

## 6. Critério de encerramento do roadmap

A issue #73 acompanha a evolução v2 por fases. A **Fase 0** foi integralmente
concluída na Sprint 6; cada bloco pendente das **Fases 1, 2 e 3** deve virar
issue própria com critérios de aceite e evidência em banco, navegador e CI reais.
