# Revisão e validação da orquestração Docker

Issue: **#21 — Revisão de código e validação da orquestração Docker**

Este documento registra a revisão da orquestração do monorepo e o gate automatizado
que pode ser reexecutado antes de cada entrega.

## Como executar

```bash
bash scripts/validar_orquestracao_docker.sh
# também valida o build das imagens da stack base:
bash scripts/validar_orquestracao_docker.sh --build
```

O script:

1. renderiza todas as combinações de compose com `docker compose config --format json`;
2. exige os serviços essenciais (`postgres`, `redis`, `servico-pedidos`,
   `servico-estoque`, `servico-autenticacao`, `servico-notificacoes` e `frontend-pwa`);
3. detecta portas publicadas em conflito, considerando porta, protocolo e `host_ip`
   (inclusive exposição em `0.0.0.0`/`::` sobre um bind em loopback);
4. confere se todos os bind mounts locais existem;
5. confere se os serviços de aplicação estão nas listas de `scripts/deploy.sh` e
   `scripts/caixanamao.service`.

## Matriz validada

| Combinação | Serviços | Resultado |
|---|---:|---|
| base (`docker-compose.yml`) | 10 | OK |
| homologação (`base + homolog`) | 9 | OK |
| TLS (`base + tls`) | 11 | OK após correção |
| homologação + TLS | 10 | OK |
| demo (`base + demo`) | 10 | OK |
| homologação + demo | 9 | OK |

O `localstack` fica fora da stack de homologação por padrão (profile `localstack`);
por isso a contagem de serviços é menor nessa combinação.

## Achado corrigido: borda TLS x PWA na mesma porta

Na combinação **base + TLS**, o `edge-tls` publicava `8080` e o serviço
`frontend-pwa` ainda herdava o mapeamento `8080:80` do compose base. O
`docker compose config` renderizava **duas publicações da mesma porta**, e a
subida local falharia com `port is already allocated`.

A correção no `docker-compose.tls.yml`:

- recolhe o `frontend-pwa` para `127.0.0.1:8081:80` (diagnóstico/loopback),
  enquanto o PWA público continua sendo servido pelo `edge-tls` em `8443`;
- recolhe `servico-notificacoes` para `127.0.0.1:8003:8003`;
- recolhe também `servico-estoque` (`50051`/`8002`) para loopback na topologia
  TLS, alinhando-a ao princípio de que só a borda publica HTTP/HTTPS.

O detector de portas do script é genérico: se o conflito for reintroduzido, a
combinação `tls` falha antes de qualquer `up`.

## Segundo achado corrigido: healthcheck da borda TLS

Na subida real da topologia `base + tls`, o `edge-tls` respondia normalmente em
`http://127.0.0.1:8080/edge-health` e em `https://127.0.0.1:8443/`, mas o
healthcheck do container usava `http://localhost/edge-health`. Dentro do
container, `localhost` resolvia para `::1` enquanto o nginx escutava IPv4,
produzindo `connection refused` e mantendo o container em `starting`/unhealthy.

O healthcheck foi alterado para `http://127.0.0.1/edge-health` (com timeout de
3 s), e o container passou a ficar `healthy` sem depender da resolução IPv6.

## Evidência de subida real

A topologia `base + tls` foi subida em um projeto Compose isolado:

```bash
docker compose -p cnm-orq21 -f docker-compose.yml -f docker-compose.tls.yml up -d --build
docker compose -p cnm-orq21 -f docker-compose.yml -f docker-compose.tls.yml ps
```

Todos os containers de aplicação ficaram `healthy`; as verificações externas
retornaram:

```text
http://127.0.0.1:8000/health      200
http://127.0.0.1:8001/health      200
http://127.0.0.1:8002/health      200
http://127.0.0.1:8003/health      200
http://127.0.0.1:8081/healthz     200
http://127.0.0.1:8080/edge-health 200
https://127.0.0.1:8443/           200 (certificado autoassinado)
```

A topologia `base + homolog` também foi exercitada em outro projeto isolado
(`cnm-orq21h`): 9 containers, todos `healthy`, com PWA em
`http://127.0.0.1:8081` e os quatro serviços de aplicação respondendo 200 em
`/health`. As topologias de demonstração foram validadas pelo `compose config`
(elas apenas reutilizam a base com variáveis de demo).

## Volumes e redes

- Os volumes nomeados (`postgres_data`, `postgres_replica_data`, `localstack_data`)
  são distintos e não são compartilhados entre primário e réplica;
- Os bind mounts usados por init do Postgres, replicação, LocalStack, PWA, borda TLS
  e estáticos de pedidos existem no repositório;
- O script valida a existência dos bind mounts em todas as combinações, mas não
  substitui os testes de integração que exercitam a stack em execução;
- O Compose usa a rede default do projeto; os nomes de serviço são usados como DNS
  (`postgres`, `redis`, `servico-estoque`, `servico-autenticacao`, `localstack`).

## Serviços e health checks

As imagens de aplicação declaram `healthcheck` nos endpoints HTTP correspondentes
(`:8000`, `:8001`, `:8002`, `:8003` e `/healthz` do PWA; a borda usa
`/edge-health`). O `deploy.sh` espera os serviços de aplicação antes de considerar
o deploy concluído, e a unit systemd sobe a mesma lista enxuta da stack.

## Limitações

O script valida a **configuração** de orquestração, bind mounts e listas de
serviços; ele não substitui:

- `bash scripts/validar_integracao.sh` para o caminho Pedidos → Estoque;
- os testes de cada serviço;
- uma subida real da stack em EC2 (health checks externos, Security Group e DNS).

Use `--build` para incluir a construção das imagens da stack base na mesma
verificação.
