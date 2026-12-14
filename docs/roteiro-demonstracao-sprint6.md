# Roteiro de Demonstração — Sprint 6

> **Projeto:** CaixaNaMão
> **Sprint:** 6 — réplicas, mensageria na entrada, SSE, auditoria SQS e hierarquia
> **Issue:** #98 — documentação e roteiro da Sprint 6
> **Script principal:** [`scripts/demo_sprint6.sh`](../scripts/demo_sprint6.sh)
> **Arquitetura:** [`arquitetura.md`](arquitetura.md) · **ADRs:** [`decisoes-tecnicas.md`](decisoes-tecnicas.md)

Este roteiro complementa o [roteiro da Sprint 5](roteiro-demonstracao-sprint5.md).
A Sprint 5 continua sendo a referência do fluxo de venda/offline/Escrow; os
blocos abaixo cobrem o que a Sprint 6 acrescentou:

1. **202 Accepted + SQS + SSE** na entrada de pedidos;
2. **duas réplicas por microsserviço**, com `X-Instance-ID` e failover de uma
   réplica de aplicação;
3. **auditoria assíncrona** via SQS e leitura na `postgres-replica`;
4. **hierarquia ADMIN → LOJA → BARRACA** no PWA e na API;
5. **orçamento de RAM** e topologia da `t3.micro`.

> [!IMPORTANT]
> Use o overlay de réplicas com o LocalStack **somente em uma demonstração
> local**. Em homologação, use SQS real e não suba o profile `localstack`.
> O script restaura a réplica derrubada em um `trap EXIT`, mas não execute o
> bloco de failover em produção.

## 1. Pré-requisitos

- Docker Engine/Compose v2 e Bash (git-bash no Windows);
- `.env` criado a partir de `.env.example` (`bash scripts/deploy.sh` também
  gera segredos; não versione o `.env`);
- certificado TLS local, se ainda não existir:
  `bash scripts/gerar_certificado_tls.sh`;
- portas `5432`, `5433`, `6379`, `4566`, `8000`–`8003`, `8080` e `8443` livres;
- `curl` e `python3`/`python` (o script usa Python para extrair JSON/UUID).

## 2. Subir a topologia de réplicas

Na raiz do repositório:

```bash
bash scripts/gerar_certificado_tls.sh
docker compose \
  -f docker-compose.yml \
  -f docker-compose.tls.yml \
  -f docker-compose.replicas.yml \
  -f docker-compose.demo.yml \
  --profile localstack up -d --build
```

Confira o estado:

```bash
docker compose ps
curl -sk https://localhost:8443/health
```

O PWA fica em `https://localhost:8443/`. O `frontend-pwa` não sobe como
container nessa combinação (profile `standalone-pwa`): o `edge-tls` serve o
diretório estático e faz proxy das APIs.

O overlay `docker-compose.demo.yml` habilita o reestoque de demonstração. Antes
do bloco assíncrono, restaure os itens de exemplo:

```bash
curl -kfsS -X POST https://localhost:8443/produtos/reestocar
```

Esse endpoint **não** existe sem o overlay demo
(`PERMITIR_REESTOQUE_DEMO=true`); em uma execução sem o overlay, use um item
que já exista no catálogo e ajuste `ITEM_ID`.

Em homologação com AWS SQS real, troque o comando por:

```bash
docker compose \
  -f docker-compose.yml \
  -f docker-compose.homolog.yml \
  -f docker-compose.tls.yml \
  -f docker-compose.replicas.yml \
  -f docker-compose.demo.yml up -d --build
```

> [!WARNING]
> O overlay demo também habilita `PERMITIR_DEV_TOKENS=true`. Retire
> `docker-compose.demo.yml` ao encerrar a apresentação.

## 3. Validar mensageria e réplicas em um comando

O script executa quatro blocos e termina com `=== DEMONSTRAÇÃO SPRINT 6 CONCLUÍDA ===`:

```bash
bash scripts/demo_sprint6.sh
```

Opções úteis:

```bash
# não alterar containers (dry-run)
bash scripts/demo_sprint6.sh --dry-run

# testar um host/borda diferente
bash scripts/demo_sprint6.sh --url https://localhost:8443

# pular apenas a derrubada da réplica
bash scripts/demo_sprint6.sh --skip-failover
```

### 3.1 Saídas que devem ser reconhecidas

**Balanceamento dinâmico:**

```text
==> [1/4] Testando balanceamento dinâmico em GET https://localhost:8443/health (8 chamadas)
    #1: HTTP 200 | X-Instance-ID=<container-1>
    #2: HTTP 200 | X-Instance-ID=<container-2>
    ...
    Instâncias distintas observadas: 2
```

Uma única instância vista em todas as chamadas pode significar que só há uma
réplica ativa, que o DNS ainda não atualizou ou que a borda está presa a um
upstream antigo. Confirme `docker compose ps` e os logs do `edge-tls`.

**Fluxo assíncrono e SSE:**

```text
    POST /pedidos/async -> HTTP 202
    {"pedido_id":"<uuid>","status":"PENDENTE",...}
    Acompanhando SSE em GET https://localhost:8443/pedidos/<uuid>/eventos (timeout 15s)...
    data: {"status":"CONFIRMADO",...}
```

O `202` comprova que a API publicou o comando e não esperou a reserva. O evento
final pode chegar como `CONFIRMADO` ou `FALHOU`; o contrato é eventual. A
observação de `FALHOU` não deve deixar o carrinho preso no PWA (fluxo validado
na issue #97).

**Failover de aplicação:**

```text
==> [3/4] Failover de réplica (servico-pedidos)
    Derrubando réplica: caixanamao-servico-pedidos-1 ...
    Failover check #1: HTTP 200
    ...
    [OK] Continuidade confirmada (4/4 HTTP 200 com ... parada).
    Restaurando réplica: ...
```

Isso comprova continuidade da borda com uma réplica de aplicação parada; **não**
é failover do PostgreSQL, cuja promoção continua manual (ADR-007).

**Memória:**

```text
==> [4/4] Consumo de memória (docker stats --no-stream)
NAME ... MEM USAGE / LIMIT ... MEM %
...
```

Compare com os limites do overlay (`160m` por serviço, `224m` para
PostgreSQL/replica). O objetivo é demonstrar o orçamento da `t3.micro`, não
provar folga em qualquer carga.

## 4. Hierarquia ADMIN → LOJA → BARRACA

Abra o PWA, entre como `ADMIN` e use **Gestão de Lojas** → **Gestão de Barracas**.
O fluxo mínimo:

1. crie uma loja com nome/slug (ex.: `Feira Central` / `feira-central`);
2. abra **Gestão de Barracas**, selecione a loja criada e crie uma barraca;
3. volte a **Gestão de Lojas** e confirme que `total_barracas` passou de 0 para 1;
4. desative a loja e confirme que o login da barraca dessa loja passa a retornar
   **403**;
5. reative a loja, faça um **novo login** da barraca (não reutilize o token
   antigo) e confirme que o PDV volta a abrir.

Pela API, com um token ADMIN:

```bash
ADMIN_TOKEN="<access_token do login ADMIN>"
curl -sk -X POST https://localhost:8443/auth/admin/lojas \
  -H "Authorization: Bearer ${ADMIN_TOKEN}" \
  -H "Content-Type: application/json" \
  -d '{"nome":"Feira Central","slug":"feira-central","ativa":true}'

curl -sk https://localhost:8443/auth/admin/lojas \
  -H "Authorization: Bearer ${ADMIN_TOKEN}"
```

O `PATCH /auth/admin/lojas/{id}` com `{"ativa":false}` deve revogar as sessões
da loja; o refresh antigo continua inválido mesmo após reativar a loja.

## 5. SQS, SSE e auditoria

### 5.1 Filas

LocalStack:

```bash
docker compose exec localstack \
  awslocal sqs list-queues
```

Esperado: `caixanamao-pedidos-criados`, `caixanamao-estoque-atualizado`,
`caixanamao-comandos-pedidos` e `caixanamao-auditoria-eventos`, além das DLQs.

O detalhe do contrato e dos envelopes está no ADR-013 e em
[`docs/comunicacoes-rest-grpc.md`](comunicacoes-rest-grpc.md).

### 5.2 Health dos workers

O `/health` da borda é roteado para o `servico-pedidos` (porta interna 8000) e
expõe o worker de comandos:

```bash
curl -sk https://localhost:8443/health
```

O health do `servico-autenticacao` fica na porta loopback 8001 e expõe o
`auditoria_sqs`:

```bash
curl -s http://127.0.0.1:8001/health | python -m json.tool
```

A ausência dos blocos `sqs_comandos_worker`/`auditoria_sqs`, ou status de erro,
significa que a fila correspondente não está sendo drenada.

### 5.3 Leitura na réplica

Com `DATABASE_READ_URL` definido no overlay de réplicas, `GET /audit/acoes` e
`GET /pedidos` usam a sessão de leitura. A réplica é **assíncrona** e não tem
fallback automático:

- escritas, login, refresh, reserva e mutações continuam no primário;
- uma listagem pode não enxergar a escrita mais recente;
- se a réplica configurada estiver indisponível, a leitura falha — remova
  `DATABASE_READ_URL` ou restabeleça a réplica para voltar ao primário.

## 6. Evidências para anexar ao PR/avaliação

A evidência da execução local desta atualização está em
[`docs/evidencias/sprint6-demo.md`](evidencias/sprint6-demo.md). Registre também
a saída real da sua sessão, não apenas o comando:

| Bloco | Comando/arquivo | Evidência mínima |
|---|---|---|
| Health e réplicas | `bash scripts/demo_sprint6.sh` | `X-Instance-ID` de 2 containers |
| Assíncrono | `POST /pedidos/async` + SSE | HTTP 202 + pelo menos um evento final |
| Failover | script, bloco 3 | 4/4 `200` com uma réplica parada e restauração |
| RAM | `docker stats --no-stream` | tabela de consumo vs. limites |
| Hierarquia | PWA/API | loja criada, barraca vinculada, 403 após desativar |
| Auditoria | `/health` e `/audit/acoes` | `auditoria_sqs` ativo e evento recente |
| Filas | `awslocal sqs list-queues` | quatro filas + DLQs |

## 7. Validação estática antes de apresentar

```bash
bash -n scripts/demo_sprint6.sh
for f in docker-compose.yml docker-compose.replicas.yml docker-compose.tls.yml docker-compose.homolog.yml; do
  docker compose -f docker-compose.yml -f "$f" config >/dev/null
done
```

O gate completo de orquestração do repositório também pode ser executado com
`bash scripts/validar_orquestracao_docker.sh` (quando disponível no ambiente).

## 8. Problemas comuns

| Sintoma | Causa provável | Ação |
|---|---|---|
| Só uma instância em `X-Instance-ID` | réplica não subiu ou borda com upstream antigo | `docker compose ps`; recrie `edge-tls` |
| `POST /pedidos/async` retorna 401 | token expirado/ausente ou credencial de seed diferente | refaça login; confira `SEED_*` no `.env` |
| SSE não recebe evento final | worker/consumidor lento, Redis indisponível ou pedido ainda pendente | consulte `/pedidos/{id}`; veja logs do worker |
| Failover retorna 502/erro | uma única réplica ou borda sem backend saudável | confirme duas réplicas e healthchecks |
| Leitura de auditoria falha | réplica configurada e indisponível | restabeleça a réplica; não há fallback automático |
| Loja desativada ainda opera | token antigo em aba aberta | faça logout/login; access tokens de BARRACA são checados por request no backend real |

## 9. Limitações que devem ser declaradas

- O failover do PostgreSQL é manual; a réplica não é promovida automaticamente.
- O canal gRPC interno usa rede isolada do Compose, sem TLS/mTLS nesta entrega.
- SQS Standard é *at-least-once*; a idempotência é dos consumidores.
- A memória observada localmente não substitui uma medição na EC2; o overlay é
  um orçamento para a `t3.micro`.
- Não há exactly-once ponta a ponta, eleição de líder, relógio lógico ou
  multicast — esses temas continuam no roadmap v2.
