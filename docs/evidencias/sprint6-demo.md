# Evidência — Demonstração Sprint 6

> **Execução:** 2026-12-14
> **Issue:** #98
> **Topologia:** `docker-compose.yml` + `tls` + `replicas` + `demo` + profile `localstack`
> **Projeto Compose usado na execução:** `cnm-doc98`
> **Alvo:** `https://localhost:8443`

Esta evidência registra a execução real do roteiro da Sprint 6 em uma máquina
local. Ela demonstra o comportamento funcional da stack; os tempos/limites de
RAM da EC2 `t3.micro` continuam sendo um orçamento a validar no ambiente de
homologação.

## 1. Subida e seed

```bash
docker compose -p cnm-doc98 \
  -f docker-compose.yml -f docker-compose.tls.yml \
  -f docker-compose.replicas.yml -f docker-compose.demo.yml \
  --profile localstack up -d --build

curl -kfsS -X POST https://localhost:8443/produtos/reestocar
```

Resultado do reestoque:

```json
{"status":"ok","mensagem":"Estoque restaurado com sucesso","itens_restaurados":6}
```

## 2. Resultado do `scripts/demo_sprint6.sh`

### Balanceamento e réplicas

```text
==> [1/4] Testando balanceamento dinâmico em GET https://localhost:8443/health (8 chamadas)
    #1: HTTP 200 | X-Instance-ID=8c9971a1df13
    #2: HTTP 200 | X-Instance-ID=0fb751030964
    #3: HTTP 200 | X-Instance-ID=0fb751030964
    #4: HTTP 200 | X-Instance-ID=8c9971a1df13
    #5: HTTP 200 | X-Instance-ID=8c9971a1df13
    #6: HTTP 200 | X-Instance-ID=8c9971a1df13
    #7: HTTP 200 | X-Instance-ID=8c9971a1df13
    #8: HTTP 200 | X-Instance-ID=0fb751030964
    Instâncias distintas observadas: 2
```

### Fluxo assíncrono

```text
==> [2/4] Testando fluxo assíncrono (202 Accepted + SSE)
    POST /pedidos/async -> HTTP 202
    {"pedido_id":"a772bdd9-e46f-5b34-912e-6a5b95bee6f5","status":"ENFILEIRADO", ...}
    Acompanhando SSE em GET https://localhost:8443/pedidos/a772bdd9-e46f-5b34-912e-6a5b95bee6f5/eventos (timeout 15s)...
event: pedido
data: {"pedido_id": "a772bdd9-e46f-5b34-912e-6a5b95bee6f5", "status": "CONFIRMADO", ..., "total": "5.50"}
```

### Failover de aplicação

```text
==> [3/4] Failover de réplica (servico-pedidos)
    Derrubando réplica: cnm-doc98-servico-pedidos-1 (total ativo antes: 2)
    Failover check #1: HTTP 200
    Failover check #2: HTTP 200
    Failover check #3: HTTP 200
    Failover check #4: HTTP 200
    [OK] Continuidade confirmada (4/4 HTTP 200 com cnm-doc98-servico-pedidos-1 parada).
    Restaurando réplica: cnm-doc98-servico-pedidos-1
```

### Memória observada

```text
NAME                               MEM USAGE / LIMIT
cnm-doc98-edge-tls-1               13.14MiB / 3.699GiB
cnm-doc98-servico-pedidos-1        79.89MiB / 160MiB
cnm-doc98-servico-pedidos-2        83.39MiB / 160MiB
cnm-doc98-servico-autenticacao-1   85.09MiB / 160MiB
cnm-doc98-servico-autenticacao-2   78.02MiB / 160MiB
cnm-doc98-servico-notificacoes-1   59.75MiB / 160MiB
cnm-doc98-servico-notificacoes-2   59.01MiB / 160MiB
cnm-doc98-servico-estoque-1        73.36MiB / 160MiB
cnm-doc98-servico-estoque-2        84.13MiB / 160MiB
cnm-doc98-postgres-1               53.36MiB / 224MiB
cnm-doc98-postgres-replica-1       21.75MiB / 224MiB
cnm-doc98-redis-1                  6.117MiB / 3.699GiB
cnm-doc98-localstack-1             405.1MiB / 3.699GiB
```

## 3. Limites desta evidência

- A execução foi local, não na EC2 `t3.micro`; o `MEM USAGE / LIMIT` mostra o
  limite do Compose e não substitui a medição na instância.
- A réplica PostgreSQL não foi promovida; o failover testado é o de uma réplica
  de aplicação (`servico-pedidos`), conforme o escopo do script.
- O LocalStack foi usado para SQS local; a topologia de homologação usa SQS
  real e não deve subir o profile `localstack`.
- O overlay `docker-compose.demo.yml` habilita reestoque/dev tokens; ele deve
  ser removido após a apresentação.
