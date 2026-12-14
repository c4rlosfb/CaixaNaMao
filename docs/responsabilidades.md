# Distribuição de Responsabilidades e Justificativas Técnicas

> **Projeto:** CaixaNaMao  
> **Sprint:** 1–6
> **Autor:** EduardoTenorioNunes (Eduardo Tenório Nunes)  
> **Status:** Aprovado pela equipe  
> **Última atualização:** 2026-12-14

---

## 1. Objetivo

Este documento atende à issue **#4 — [Issue 3] Distribuição de responsabilidades e justificativas técnicas** (Sprint 1) em duas partes:

1. **Distribuição de responsabilidades**: quem responde por cada área do projeto e como as entregas estão atribuídas no board (milestones e issues do GitHub);
2. **Justificativas técnicas**: consolidação do racional das escolhas arquiteturais — os ADRs (`docs/decisoes-tecnicas.md`, Issue #2) permanecem a fonte canônica, e as decisões não cobertas por eles são complementadas aqui.

---

## 2. Equipe

| Membro | Papel principal | Foco principal |
| --- | --- | --- |
| **c4rlosfb** | Tech Lead / Arquitetura e Backend | Serviços de Pedidos e Estoque, contratos gRPC, Padrão Escrow e Batch Sync Offline, fila de comandos/SSE, réplicas e padrões transversais (UUID, Circuit Breaker, notificações SQS) |
| **LuanCasDias** | Infraestrutura, Operação e Frontend/PWA | Docker/docker-compose, AWS (`t3.micro`, API Gateway HTTPS, Auto Scaling), overlay de réplicas/tuning de RAM, CI, PWA Offline-First (`Service Worker` + `IndexedDB`) |
| **EduardoTenorioNunes** | Documentação Técnica, Dados e Segurança | Documentos e diagramas, PostgreSQL com replicação/read-replica, schema Multi-Tenant/Cotas, Redis Lock, JWT com RBAC de três níveis (`ADMIN`/`LOJA`/`BARRACA`), auditoria SQS e TLS |

A atribuição por área segue o board do projeto; o balanceamento é revisitado na planning de cada sprint e mudanças são registradas nas issues.

---

## 3. Distribuição de Responsabilidades

### 3.1 Por área técnica

| Área | Responsável principal | Revisão padrão |
| --- | --- | --- |
| Arquitetura e ADRs (ADR-001 a ADR-015) | c4rlosfb | EduardoTenorioNunes |
| Serviços de Pedidos e Estoque (REST + gRPC), contratos `.proto`, Padrão Escrow e Sync Offline | c4rlosfb | EduardoTenorioNunes |
| Infraestrutura local (Docker/compose), Deploy AWS (`t3.micro` + HTTPS), réplicas e CI | LuanCasDias | c4rlosfb |
| Banco de dados, consistência e Multi-Tenancy (`estoque_db`, `cotas_terminais`, replicação, Redis Lock) | EduardoTenorioNunes | c4rlosfb |
| Autenticação (JWT com RBAC `ADMIN`/`LOJA`/`BARRACA`), hierarquia de lojas, auditoria SQS e segurança (TLS/HTTPS) | EduardoTenorioNunes | c4rlosfb |
| Documentação técnica e diagramas | EduardoTenorioNunes | c4rlosfb |
| Serviço de Notificações (SQS), Circuit Breaker e fluxo assíncrono de pedidos | c4rlosfb | EduardoTenorioNunes |
| Demonstração final e integração | Todos | — |

### 3.2 Por sprint (rastreabilidade com o board)

| Sprint | Issue | Entrega | Responsável |
| --- | --- | --- | --- |
| 1 | #2 | Validação da estrutura do repositório | LuanCasDias |
| 1 | #3 | Documento de definição e planejamento da arquitetura | c4rlosfb |
| 1 | #4 | **Este documento** (responsabilidades + justificativas) | EduardoTenorioNunes |
| 2 | #5 | Serviço de Pedidos com endpoints REST | c4rlosfb |
| 2 | #6 | Serviço de Estoque e servidor gRPC | c4rlosfb |
| 2 | #7 | Contrato `.proto` e integração gRPC Pedidos ↔ Estoque | c4rlosfb |
| 2 | #8 | Ambiente AWS e deploy inicial de container | LuanCasDias |
| 2 | #9 | Documentação das comunicações REST e gRPC | EduardoTenorioNunes |
| 3 | #10 | Padrão UUID para rastreio de transações | c4rlosfb |
| 3 | #11 | PostgreSQL com replicação Master/Slave | EduardoTenorioNunes |
| 3 | #12 | Exclusão mútua distribuída com Redis Lock | EduardoTenorioNunes |
| 3 | #13 | Documentação do modelo de consistência e exclusão mútua | EduardoTenorioNunes |
| 3 | #37 | Interface Web do Terminal do Ambulante e Simulador Multi-Vendedor | LuanCasDias |
| 3 | #38 | Endpoint de Catálogo de Produtos e Montagem Estática no `servico-pedidos` | LuanCasDias |
| 3 | #39 | Painel de Concorrência e Rastreabilidade UUID (Redis Lock & Telemetria) | LuanCasDias |
| 4 | #14 | Serviço de Autenticação com JWT, RBAC (`ADMIN`/`BARRACA`) e Multi-Tenancy | EduardoTenorioNunes |
| 4 | #15 | AWS API Gateway (HTTPS, CORS e Roteamento para PWA) | LuanCasDias |
| 4 | #16 | Circuit Breaker nos microsserviços | c4rlosfb |
| 4 | #17 | Auto Scaling e monitoramento (CloudWatch) | LuanCasDias |
| 4 | #18 | Criptografia TLS e Contexto Seguro HTTPS para o PWA | EduardoTenorioNunes |
| 4 | #50 | Evolução Multi-Tenant do `estoque_db` e Tabela de Cotas por Terminal (Escrow) | EduardoTenorioNunes |
| 4 | #51 | Padrão Escrow via gRPC no `servico-estoque` (Alocação, Consumo e Revogação de Cota) | c4rlosfb |
| 4 | #52 | Sincronização Offline em Lote Idempotente (`POST /pedidos/sincronizar-offline`) e Revogação ADMIN | c4rlosfb |
| 4 | #53 | Aplicativo Web PWA Offline-First com Service Worker, `IndexedDB` e Painel ADMIN | LuanCasDias |
| 5 | #19 | Serviço de Notificações com AWS SQS | c4rlosfb |
| 5 | #20 | Diagrama de arquitetura e relatório técnico final | EduardoTenorioNunes |
| 5 | #21 | Revisão de código e validação da orquestração Docker | LuanCasDias |
| 5 | #22 | Ambiente e roteiro da demonstração prática | Todos |
| 5 | #54 | Deploy do PWA (Multi-Stage `nginx:alpine`) + Stack Completa na EC2 `t3.micro` com HTTPS | LuanCasDias |
| 6 | #90 | Hierarquia v2 em 3 níveis (`ADMIN` → `LOJA` → `BARRACA`), banco/Auth/RBAC | EduardoTenorioNunes |
| 6 | #91 | Unificação gRPC Pedidos ↔ Estoque e remoção do acoplamento HTTP de reestoque | c4rlosfb |
| 6 | #92 | Réplicas de backend, gRPC round-robin, `X-Instance-ID` e histórico compartilhado em Redis | c4rlosfb |
| 6 | #93 | Overlay de réplicas, DNS dinâmico no Nginx e tuning de RAM para `t3.micro` | LuanCasDias |
| 6 | #94 | Pipeline GitHub Actions de validação de backend, PWA e infraestrutura | LuanCasDias |
| 6 | #95 | Fila de comandos SQS na entrada, `202 Accepted`, competing consumers e SSE | c4rlosfb |
| 6 | #96 | Consumidor SQS de auditoria e roteamento de leituras para `postgres-replica` | EduardoTenorioNunes |
| 6 | #97 | Suporte ao perfil LOJA e fluxo assíncrono/SSE no PWA | LuanCasDias |
| 6 | #98 | Atualização da arquitetura, ADRs e roteiro de demonstração da Sprint 6 | EduardoTenorioNunes |

### 3.3 Fluxo de colaboração

- **Uma branch por issue** (padrão `docs/issue-<n>-<tema>` ou `fix/issue-<n>-<tema>`), integrada via Pull Request para a branch `dev`;
- **Revisão cruzada**: todo PR precisa de aprovação de pelo menos um membro que não seja o autor (pares sugeridos na seção 3.1);
- **Commits semânticos** (`docs:`, `feat:`, `fix:`) sempre referenciando a issue (`closes #N`);
- **Definição de pronto (DoD)**:
  - *Código*: lint e testes passando, serviço funcionando via `docker-compose` e PR aprovado;
  - *Documentação*: conteúdo revisado por outro membro, markdownlint sem erros e links válidos.

---

## 4. Justificativas Técnicas das Escolhas Arquiteturais

As decisões estruturais estão registradas nos **ADRs** (`docs/decisoes-tecnicas.md` — Issue #2); a tabela abaixo consolida o racional de cada uma e as escolhas complementares vêm na sequência.

### 4.1 Decisões registradas em ADR

| Decisão | Justificativa central | ADR |
| --- | --- | --- |
| REST externo + gRPC interno | API de borda com compatibilidade universal e depuração simples; chamada crítica Pedidos → Estoque com contrato tipado e baixa latência (HTTP/2 + Protobuf) sob concorrência | ADR-001, ADR-002 |
| Cluster único PostgreSQL com databases lógicos | Isolamento lógico (um database e credenciais por serviço) com custo operacional de um único container; replicação física futura sem mudança de código | ADR-003 |
| Redis como lock distribuído na reserva | Exclusão mútua entre instâncias com TTL (auto-liberação em caso de crash) e latência abaixo de 1 ms no caminho crítico | ADR-004 |
| AWS SQS para eventos assíncronos | Desacoplamento dos fluxos não críticos sem operar broker próprio; integração direta via `boto3` e emulação local com LocalStack | ADR-005 |
| Padrão UUID para rastreio distribuído | Correlação ponta a ponta (`correlation_id` e `request_id`) via HTTP, gRPC e SQS com overhead desprezível na `t3.micro` | ADR-006 |
| Replicação Streaming Assíncrona PostgreSQL | Alta disponibilidade e leitura/diagnóstico com réplica hot standby (`postgres-replica`) cabendo na `t3.micro` | ADR-007 |
| Multi-Tenancy por Barraca, RBAC (`ADMIN`/`BARRACA`) e `terminal_id` | Isolamento lógico por `barraca_id` no banco e no Redis Lock (`lock:estoque:{barraca_id}:{item_id}`), login compartilhado por barraca com distinção de aparelho via `terminal_id` e recuperação administrativa de cotas | ADR-008 |
| Operação Offline-First via Padrão Escrow e PWA (`IndexedDB`) | Alocação prévia de cota por `terminal_id` torna conflitos offline matematicamente impossíveis; sincronização em lote idempotente por `pedido_id` (UUIDv4) ao reconectar | ADR-009 |
| Deploy PWA em Contexto Seguro (HTTPS) e Otimização na `t3.micro` | Terminação HTTPS via AWS API Gateway + TLS para habilitar Service Workers fora de `localhost`, URL da API configurável em runtime para o IP efêmero do Sandbox e container estático `nginx:alpine` (~5–15 MB RAM, sem Node dev na EC2) | ADR-010 |
| OAuth 2.0 + PKCE e auditoria append-only | Autorização delegada sem expor `client_secret`, `state` one-time e trilha imutável com escopo de tenant | ADR-011 |
| Roadmap v2 | Planejamento de SaaS, CI/CD, TLS 443 e HA sem alterar os contratos da entrega acadêmica | ADR-012 |
| Mensageria na entrada + SSE + auditoria SQS | Fila de comandos Standard com competing consumers reduz o acoplamento do `POST /pedidos`; SSE usa histórico em Redis; auditoria é assíncrona e idempotente | ADR-013 |
| Réplicas + DNS dinâmico + tuning `t3.micro` | Duas réplicas por serviço sem portas públicas, borda nginx com resolver do Compose, gRPC `round_robin`, Redis compartilhado e orçamento de RAM | ADR-014 |
| gRPC unificado + leitura na réplica | `Reestocar` no contrato gRPC; `GET /pedidos` e `GET /audit/acoes` podem usar `DATABASE_READ_URL`, com falha explícita se a réplica estiver configurada e indisponível | ADR-015 |

### 4.2 Escolhas complementares (não cobertas por ADR)

- **Três microsserviços** (autenticação, pedidos e estoque): fronteiras por domínio de negócio que cobrem todos os padrões exigidos pelo trabalho — REST, gRPC, mensageria assíncrona e consistência distribuída — sem over-engineering;
- **Python 3.12 + FastAPI + grpcio**: produtividade da equipe e ecossistema maduro para tudo que o projeto precisa (`boto3`, SQLAlchemy/Alembic, `redis-py`), com documentação OpenAPI gerada automaticamente e suporte nativo a gRPC;
- **PostgreSQL 16**: transações ACID necessárias à consistência forte do estoque, replicação física simples planejada para a Sprint 3 e suporte nativo a UUID;
- **Docker e docker-compose**: ambiente local reproduzível e caminho direto de migração para containers na AWS;
- **Divisão do trabalho por área** (backend, infraestrutura, documentação + dados): maximiza o paralelismo — infraestrutura e documentação não bloqueiam o caminho crítico do backend (Sprint 2) — e garante revisão cruzada entre áreas distintas.

---

## 5. Referências

- [`docs/arquitetura.md`](./arquitetura.md) — Definição e planejamento da arquitetura (Issue #2, atualizada na Sprint 6);
- [`docs/decisoes-tecnicas.md`](./decisoes-tecnicas.md) — Architecture Decision Records (ADR-001 a ADR-015);
- [`docs/roteiro-demonstracao-sprint6.md`](./roteiro-demonstracao-sprint6.md) — roteiro e evidências da Sprint 6;
- Board do projeto — milestones Sprint 1–6 com as respectivas issues e responsáveis.

> **Nota:** os ADRs-008 a ADR-010 cobrem as Sprints 4 e 5; os ADRs-011 a ADR-015 registram OAuth/auditoria, o roadmap v2 e as decisões da Sprint 6. A matriz de rastreabilidade acima inclui as issues #90–#98.
