# Relatório Técnico Final — CaixaNaMão

> **Projeto:** CaixaNaMão — plataforma distribuída para vendedores ambulantes
> **Disciplina:** Sistemas Distribuídos — IFSULDEMINAS
> **Entrega:** Sprint 5 / defesa final
> **Última atualização:** 2026-12-07
> **Documento de arquitetura:** [`arquitetura.md`](arquitetura.md)
> **Roteiro de demonstração:** [issue #22](https://github.com/c4rlosfb/CaixaNaMao/issues/22) (runbook da Sprint 5)

## 1. Resumo executivo

O CaixaNaMão atende a operação de venda de barracas em eventos de grande
público. A solução combina um PWA offline-first, uma API de pedidos que
coordena estoque via gRPC, um serviço de estoque com exclusão mútua no Redis e
um serviço de autenticação com OAuth 2.0 + PKCE e auditoria append-only.
Toda a stack roda em Docker Compose, com PostgreSQL primário + réplica
streaming, Redis, SQS/LocalStack e uma borda nginx TLS opcional.

A entrega final prioriza três propriedades: **consistência forte na reserva de
estoque**, **continuidade da venda durante perda de conectividade** e
**rastreabilidade/autoria das ações**.

## 2. Requisitos e onde foram atendidos

| Requisito | Solução | Evidência |
|---|---|---|
| Evitar venda dupla do último item | Redis Lock atômico + lease + reconferência + UPDATE condicional | `docs/consistencia-exclusao-mutua.md`, suíte do estoque |
| Venda offline sem perder dados | PWA IndexedDB + fila de vendas + `POST /pedidos/sincronizar-offline` com cotas Escrow | `frontend-pwa/js/db.js`, `servico-pedidos/app/services/pedido_service.py`, suíte de pedidos |
| Idempotência de retry | `Idempotency-Key` → `pedido_id` determinístico; ledger `movimentacoes` com unique constraint | testes de pedidos/estoque |
| Autenticação forte e autoria | JWT HS256 de curta duração, refresh opaco, OAuth Authorization Code + PKCE S256 | `servico-autenticacao`, suíte OAuth |
| Trilha imutável | `audit_logs` append-only, trigger PostgreSQL, consulta com RBAC | migration `0002`, testes de auditoria |
| Eventos desacoplados | SQS para `PedidoCriado`/`EstoqueAtualizado`, consumidor idempotente e DLQ | `servico-notificacoes`, testes SQS |
| Operação em nuvem | Compose base/homolog/TLS, API Gateway ou edge nginx, scripts de deploy | `docs/deploy-aws.md` |
| Qualidade e reprodutibilidade | ruff, pytest, testes de integração, validação de compose | `pyproject.toml`, `scripts/validar_*` |

## 3. Arquitetura em uma página

```text
PWA (online/offline)
  ├── HTTPS → API Gateway (nuvem) ou edge-tls nginx (autocontido)
  ├── login local/OAuth → servico-autenticacao
  └── pedidos/cotas ────→ servico-pedidos
                              ├── gRPC ──→ servico-estoque ──→ PostgreSQL estoque_db
                              │                └── Redis Lock
                              └── SQS ───→ servico-notificacoes
                                             └── DLQ / canais
PostgreSQL primário ── WAL streaming ──→ réplica hot standby
```

O diagrama detalhado, incluindo bordas, todos os containers e o fluxo de
eventos, está em [`arquitetura.md`](arquitetura.md).

## 4. Decisões arquiteturais principais

- **ADR-004 — Redis Lock:** lock atômico com TTL, watchdog de renovação e
  liberação compare-and-delete; Redis com `noeviction` para não ejetar locks.
- **ADR-005 — SQS best-effort:** eventos são publicados após o commit; falha de
  publicação não desfaz a venda e é registrada para recuperação.
- **ADR-007 — réplica streaming:** primário + hot standby; leitura de negócio
  permanece no primário para consistência.
- **ADR-008/009 — multi-tenancy e Escrow:** `barraca_id` isola estoque, cotas e
  autorização; terminal mantém cota local e sincroniza por lote.
- **ADR-011 — OAuth/PKCE e auditoria:** o `state` é consumido uma vez, o
  `client_secret` fica no backend e a trilha é append-only.

## 5. Componentes entregues

| Componente | Responsabilidade |
|---|---|
| `frontend-pwa` | App Shell offline-first, catálogo, carrinho, fila de vendas, cotas, OAuth e auditoria |
| `servico-autenticacao` | Login local/OAuth, JWT/refresh, RBAC, seed e auditoria |
| `servico-pedidos` | REST de pedidos/cotas, validação de preço, sincronização offline, Circuit Breaker e eventos |
| `servico-estoque` | gRPC de reserva/liberação, Escrow por terminal, lock Redis e ledger |
| `servico-notificacoes` | Consumidor SQS idempotente e canais de notificação |
| `postgres`/`postgres-replica` | Dados transacionais e hot standby |
| `redis` | Lock distribuído e fallback de idempotência do consumidor |
| `edge-tls` | TLS 1.2/1.3, redirect, PWA e proxy same-origin |
| `localstack` | SQS local opcional para desenvolvimento |

## 6. Segurança e isolamento

- JWT é validado **localmente** nos serviços de negócio (HS256), sem tornar o
  auth um ponto síncrono no caminho da venda.
- OAuth usa Authorization Code + PKCE S256; `state` persistido com TTL e
  consumo transacional; redirect URI fail-closed quando a allowlist está vazia.
- Toda operação de negócio carrega `barraca_id` do token; consultas de
  auditoria e catálogo aplicam o escopo no servidor, não no cliente.
- Rotas de auditoria são somente leitura; a mutação interna exige token
  `INTERNAL_AUDIT_TOKEN`; a borda TLS expõe apenas `GET /audit/acoes`.
- Segredos ficam em `.env` não versionado; o deploy cria `.env` com permissão
  `0600` e segredos aleatórios.

## 7. Resiliência e falhas testadas

| Cenário | Comportamento esperado |
|---|---|
| Redis indisponível | aquisição falha fechada; a reserva não corre risco de dupla venda |
| Serviço de estoque lento/indisponível | Circuit Breaker evita cascata; resposta controlada ao operador |
| SQS indisponível | venda já commitada permanece; evento é best-effort e observável |
| Consumidor recebe evento repetido | claim idempotente antes do envio; DLQ para contrato inválido |
| Réplica atrasada | leitura crítica continua no primário; RPO documentado |
| Logout/expiração no PWA | fila local preservada e sessão encerrada sem vazar modal/token |

## 8. Validação e evidências

Execute a partir da raiz:

```bash
# Unidades e lint (cada serviço tem seu venv)
(cd servico-pedidos && .venv/Scripts/python.exe -m pytest -q)
(cd servico-estoque && .venv/Scripts/python.exe -m pytest -q)
(cd servico-autenticacao && .venv/Scripts/python.exe -m pytest -q)
(cd servico-notificacoes && .venv/Scripts/python.exe -m pytest -q)

# Integração (stack no ar)
pytest tests/integracao -v

# Orquestração / borda
bash scripts/validar_orquestracao_docker.sh
bash scripts/verificar_tls.sh --url https://localhost:8443 --http-url http://localhost:8080 --insecure
```

As contagens exatas de testes devem ser registradas no runbook de demonstração
no momento da execução; não são fixadas neste relatório para evitar números
obsoletos após novas PRs.

## 9. Limitações conhecidas

- O sandbox AWS Academy usa uma `t3.micro` e IP efêmero; não há HA real,
  RDS/ElastiCache nem certificado público na 443 nesta entrega.
- PostgreSQL usa replicação assíncrona com promoção manual; não há failover
  automático.
- Publicação SQS é best-effort; não há outbox transacional.
- A border TLS autocontida usa certificado autoassinado/mkcert em homologação.
- O modo demo usa um backend mock no navegador; não substitui a validação dos
  serviços reais.
- A evolução SaaS multi-loja, CI/CD completo e HA está no roadmap v2, não na
  v1.

## 10. Roadmap v2

O plano de evolução (três níveis de tenancy, CI/CD, TLS 443, RDS/ElastiCache e
ALB/ASG) está registrado na [issue #73](https://github.com/c4rlosfb/CaixaNaMao/issues/73),
com a decisão no ADR-012. É trabalho futuro e não altera os contratos desta entrega.
