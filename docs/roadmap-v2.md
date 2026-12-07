# Roadmap de Evolução — CaixaNaMão v2 (Production-Ready SaaS)

> **Status:** Planejado — trabalho futuro (pós-Sprint 5), sem implementação nesta entrega.
> **Issues relacionadas:** #73 (roadmap), ADR-012 em [`decisoes-tecnicas.md`](decisoes-tecnicas.md).
> **Base atual:** v1 acadêmica, documentada em [`arquitetura.md`](arquitetura.md) e
> [`relatorio-tecnico-final.md`](relatorio-tecnico-final.md).

Este documento registra a decisão de evolução para uma plataforma SaaS
multi-organização. A v1 permanece congelada para preservar os contratos,
migrations e evidências da Sprint 5. Nenhum item abaixo deve ser tratado como
implementado antes de sua respectiva fase e critérios de saída.

## 1. Objetivo e não-objetivos

A v2 transforma a operação de uma barraca em uma operação de várias lojas
(organizações), com autoatendimento, isolamento por loja, CI/CD, TLS na porta
padrão e infraestrutura desacoplada.

**Não faz parte desta PR:** criar código de multi-tenancy de 3 níveis, emitir
certificado público, provisionar RDS/ElastiCache/ALB ou configurar branch
protection. Esses itens são fases incrementais descritas abaixo.

## 2. Arquitetura alvo

```text
ADMIN (plataforma)                         acesso global, lojas e suporte
  └── LOJA / ORGANIZAÇÃO (loja_id)        catálogo, barracas e operadores da loja
        └── BARRACA (barraca_id)          PDV, terminais e cotas Escrow
```

| Papel | Escopo | Exemplos de operação |
|---|---|---|
| `ADMIN` | global | criar/desativar lojas, mover operadores, auditoria global |
| `LOJA` | próprio `loja_id` | CRUD de barracas, operadores, catálogo e auditoria da loja |
| `BARRACA` | próprio `barraca_id` | venda online/offline, cotas e auditoria da barraca |

Invariantes que precisam sobreviver à migração:

- `barraca_id` continua sendo a fronteira de estoque, cotas e RBAC.
- `loja_id` é a fronteira de administração; uma loja nunca vê barracas de outra.
- O JWT passa a carregar `loja_id` quando o papel for `LOJA`, mantendo `ADMIN` e
  `BARRACA` retrocompatíveis.
- O Redis Lock passa a usar a chave `lock:estoque:{barraca_id}:{item_id}` e a
  chave de cotas continua isolada por `(barraca_id, item_id, terminal_id)`.
- Auditoria é append-only e filtra por `barraca_id`/`loja_id` no servidor,
  nunca apenas no cliente.

## 3. Fases de entrega

### Fase 0 — Fundação de identidade e migração (bloqueante)

1. Migration reversível: `lojas(id, nome, slug UNIQUE, ativa, criado_em)` e
   `barracas.loja_id UUID NOT NULL FK`.
2. Backfill: uma loja “CaixaNaMão Demo” para os dois tenants canônicos já
   existentes; nenhum `barraca_id` pode ficar nulo.
3. Claims `loja_id`, endpoints `/auth/admin/lojas` e `/auth/loja/barracas`, e
   testes de isolamento com duas lojas e duas barracas por loja.
4. Seed idempotente e migration testada em banco v1 com dados.

**Saída:** duas lojas operam no mesmo banco sem leitura/escrita cruzada, e um
JWT `LOJA` não consegue consultar outra loja por query param.

### Fase 1 — Operadores OAuth e catálogo da loja

1. `GET/PATCH` de operadores com escopo `ADMIN`/`LOJA`, incluindo
   `PATCH /auth/.../usuarios/{id}/barraca`.
2. Revogação imediata dos `refresh_tokens` do operador movido e evento
   `OPERADOR_VINCULADO_BARRACA` na auditoria.
3. Convite one-time assinado com TTL para pré-vincular `(email, barraca_id)`;
   o login OAuth nunca deve aceitar uma barraca escolhida livremente pelo
   usuário.
4. RPCs `CriarItem`, `AtualizarItem` e `AjustarEstoque`, com validação
   `loja_id`/`barraca_id`, lock distribuído e proteção da soma
   `cotas_terminais + quantidade_disponivel`.
5. Rotas REST `/loja/barracas/{barraca_id}/itens` com RBAC e auditoria
   `ITEM_CRIADO`, `ITEM_ATUALIZADO`, `ESTOQUE_AJUSTADO`.

**Saída:** uma loja cria/edita seu catálogo e reposição sem tocar em outra;
um ajuste concorrente não deixa `quantidade_disponivel` negativa nem cota órfã.

### Fase 2 — Ciência operacional: CI/CD, TLS e observabilidade

1. Workflow GitHub Actions em `pull_request` e `push` para `dev`/`main`:
   ruff + pytest dos quatro serviços; PostgreSQL/Redis de serviço para a suíte
   `-m postgres`; `node --input-type=module --check` e testes de `oauth.js`/
   `db.js`; `bash -n`; validação YAML/JSON; builds Docker.
2. Branch protection exigindo checks verdes e uma aprovação.
3. TLS 443:
   - **Opção A:** `certbot` DNS-01 no DuckDNS + `edge-tls` publicando
     `80/443` (`EDGE_HTTPS_PORT=443`);
   - **Opção B:** CloudFront + ACM para o PWA e API Gateway com domínio
     customizado. A escolha depende de custo e da disponibilidade do domínio.
4. Métricas e SLOs: latência p95, taxa de 5xx, idade da fila SQS, locks
   expirados, falhas de auditoria e saturação dos containers.

**Saída:** toda PR executa a validação completa e o PWA responde em
`https://<domínio>/` com certificado confiável, sem exceção manual.

### Fase 3 — Alta disponibilidade real

1. PostgreSQL em RDS Multi-AZ + read replica; retirar o primário/réplica
   containerizados da topologia de produção.
2. Redis em ElastiCache com `noeviction`; SQS nativo com IAM Role e sem
   LocalStack; segredos em Secrets Manager/SSM.
3. ALB com TLS ACM na frente de ASG stateless ou migração para ECS Fargate;
   health checks e escala horizontal por CPU/latência.
4. Runbooks de failover, restore, rotação de credenciais e custos.

**Saída:** uma instância pode ser substituída sem perda de estoque, cotas ou
sessões; um failover de banco não exige mudança de código.

## 4. Estratégia de migração e compatibilidade

- A v1 continua sendo a fonte dos contratos atuais; novas colunas entram
  anuláveis, recebem backfill e só então viram `NOT NULL`.
- Nenhuma migration da v2 pode apagar dados de `pedidos`, `itens`,
  `cotas_terminais` ou `audit_logs` sem backup e janela de manutenção.
- O PWA v1 deve continuar funcionando contra a API v2 durante a transição;
  feature flags controlam telas de loja e operadores.
- A auditoria ganha `loja_id` como contexto adicional; eventos antigos
  permanecem consultáveis pelo escopo `ADMIN`.
- O rollout é por fase; não se abre a fase seguinte enquanto os critérios de
  saída da anterior não estiverem verdes.

## 5. Riscos e decisões pendentes

| Risco | Mitigação |
|---|---|
| Vazamento cross-loja em query/Redis/auditoria | testes negativos por tenant; escopo no servidor; revisão de segurança |
| Complexidade de migration em banco já semeado | migration reversível + backfill + ensaio em cópia de produção |
| Custo de RDS/ElastiCache/ALB no AWS Academy | executar v2 fora da conta do laboratório ou usar Orçamento/alerta |
| Certificado 443 depende de DNS/CA | opção B (ACM/CloudFront) ou DNS-01; não usar certificado autoassinado |
| CI sem cobertura de PWA | `node --test` + `fake-indexeddb`; bloquear merge sem checks |

## 6. Critério de encerramento do roadmap

A issue #73 é considerada **documentada e encerrada como roadmap**, não como
implementação da v2. Cada fase acima deve virar uma issue própria com seus
critérios de aceite; somente a fase correspondente pode ser marcada como
concluída após evidência executada em banco, navegador e CI reais.
