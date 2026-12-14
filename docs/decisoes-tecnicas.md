# Decisões Técnicas — Architecture Decision Records (ADRs)

> **Projeto:** CaixaNaMao  
> **Sprint:** 1–5  
> **Autor:** c4rlosfb  
> **Status:** Aprovado pela equipe  
> **Última atualização:** 2026-11-29

Cada ADR segue o formato: **Contexto → Decisão → Justificativa → Consequências → Alternativas rejeitadas**.

---

## ADR-001: gRPC para Comunicação Interna entre Microsserviços

**Status:** Aceito

### Contexto

O `servico-pedidos` precisa verificar e reservar estoque no `servico-estoque` de forma
síncrona e em tempo real durante o fluxo de criação de pedido. Essa chamada é feita
sob alta concorrência (múltiplos terminais simultâneos) e é o ponto mais
latência-sensível do sistema.

### Decisão

A comunicação **síncrona entre `servico-pedidos` e `servico-estoque`** utilizará **gRPC** com contratos definidos em
Protocol Buffers (`.proto`) centralizados na pasta `shared-protos/`.

Escopo desta decisão: a chamada crítica `CheckAndReserve` (Pedidos → Estoque). A comunicação entre outros serviços
(ex: validação de JWT no `servico-pedidos`) usa validação local HS256, sem chamada de rede adicional.

### Justificativa

| Critério | gRPC | REST/JSON |
|---|---|---|
| **Serialização** | Binária (Protobuf) — ~5–10× menor que JSON | Textual — verboso |
| **Tipagem** | Forte — contrato compilado, erros em build time | Fraca — erros só em runtime |
| **Protocolo** | HTTP/2 — multiplexado, sem head-of-line blocking | HTTP/1.1 — sem multiplexação |
| **Latência** | Menor (binário + HTTP/2) | Maior (parsing JSON + HTTP/1.1) |
| **Contrato explícito** | `.proto` é a fonte da verdade entre equipes | Depende de documentação informal |

Em um sistema onde a reserva de estoque deve completar dentro de um lock Redis com
TTL de 5 segundos, reduzir a latência de comunicação é crítico.

### Consequências

- **Positivas:** Latência interna prevista < 50 ms; contratos explícitos evitam regressões de integração.
- **Negativas:** Curva de aprendizado na geração de stubs (`grpc_tools.protoc`); debugging menos imediato que inspecionar JSON.
- **Ação necessária:** Pipeline de build de cada serviço deve rodar `protoc` para gerar stubs Python a partir de `shared-protos/*.proto`.

### Alternativas Rejeitadas

- **REST/JSON interno:** Mais simples de debugar, mas latência mais alta e sem tipagem garantida em build time.
- **Apache Kafka:** Protocolo assíncrono — inadequado para uma operação síncrona de reserva que bloqueia o usuário aguardando confirmação.

---

## ADR-002: REST/JSON para a API Externa

**Status:** Aceito

### Contexto

Os terminais móveis dos vendedores precisam se comunicar com o backend. Esses
terminais podem ser apps mobile, PWAs ou até clientes HTTP simples. A API precisa
ser simples de consumir, de fácil depuração em campo e compatível com qualquer
plataforma de cliente.

### Decisão

A **API pública** (clientes externos → sistema) será exposta como **REST sobre HTTP/1.1
com payload JSON**, implementada no `servico-pedidos` usando FastAPI.

### Justificativa

| Critério | REST/JSON | gRPC |
|---|---|---|
| **Compatibilidade** | Universal — qualquer HTTP client | Requer biblioteca gRPC no cliente |
| **Debugabilidade** | Alto — curl, Postman, logs legíveis | Baixo — payload binário |
| **Onboarding** | Imediato — padrão da indústria | Requer aprendizado de Protobuf |
| **Ecossistema mobile** | Nativo | Suporte parcial em algumas plataformas |
| **Documentação automática** | FastAPI gera OpenAPI/Swagger | Requer tooling adicional |

A latência adicional do JSON na borda externa é aceitável (< 200 ms p95), pois o
gargalo real está na operação de reserva de estoque, não na serialização da resposta.

### Consequências

- **Positivas:** Qualquer terminal consegue integrar sem dependência de SDK; documentação interativa gerada automaticamente pelo FastAPI (`/docs`).
- **Negativas:** Payload JSON maior que Protobuf; sem verificação de contrato em build time no lado do cliente.
- **Ação necessária:** Manter o schema OpenAPI atualizado a cada alteração de endpoint.

### Alternativas Rejeitadas

- **GraphQL:** Overkill para o caso de uso atual; adiciona complexidade sem benefício tangível com poucos tipos de recursos.
- **gRPC-Web:** Reduziria a latência, mas exige proxy (Envoy/grpc-gateway) e aumenta a complexidade operacional da Sprint 1.

---

## ADR-003: Único Cluster PostgreSQL com Databases Lógicos Isolados

**Status:** Aceito

### Contexto

O padrão de microsserviços recomenda que cada serviço possua seu próprio armazenamento
de dados para garantir isolamento e evitar acoplamento via banco compartilhado.
Entretanto, configurar e operar três servidores PostgreSQL distintos na fase inicial
do projeto adiciona overhead operacional desnecessário.

### Decisão

O sistema utilizará **um único cluster PostgreSQL 16** hospedando **três databases
lógicos independentes**, um por microsserviço:

```
pedidos_db      → exclusivo do servico-pedidos
estoque_db      → exclusivo do servico-estoque
autenticacao_db → exclusivo do servico-autenticacao
```

Cada serviço conecta-se **somente ao seu database** usando um usuário PostgreSQL
com permissões restritas (`GRANT` mínimo). Nenhum serviço conhece ou acessa o
database do outro.

> **Cuidado de bootstrap:** O PostgreSQL concede `CONNECT` a `PUBLIC` por padrão.
> O script de inicialização deve executar `REVOKE CONNECT ON DATABASE <db> FROM PUBLIC`
> em cada database e conceder acesso somente ao usuário correspondente, garantindo
> que credenciais de um serviço não consigam conectar-se ao database de outro.

### Justificativa

| Critério | Cluster Único + DBs Lógicos | 3 Servidores Distintos |
|---|---|---|
| **Isolamento lógico** | ✅ Total (databases distintos) | ✅ Total |
| **Acoplamento de dados** | ✅ Nenhum (credenciais isoladas) | ✅ Nenhum |
| **Complexidade operacional (Sprint 1)** | ✅ Baixa (1 container) | ❌ Alta (3 containers) |
| **Custo de infra (agora)** | ✅ Mínimo | ❌ Triplicado |
| **Preparação para replicação** | ✅ Replicação física do cluster único (Sprint 3+) | ❌ Replicação por servidor |
| **Overhead de configuração** | ✅ Único `docker-compose` entry | ❌ Três entries separados |

O **isolamento lógico é suficiente** para microsserviços enquanto o acesso entre
databases for proibido por design e enforcement de credenciais. O acoplamento que
o padrão busca evitar é o acesso cruzado de dados, não a colocalização física.

### Consequências

- **Positivas:** Ambiente de desenvolvimento simples; um único ponto de replicação física quando Eduardo implementar HA na Sprint 3.
- **Negativas:** Falha do cluster PostgreSQL afeta todos os serviços simultaneamente (single point of failure). Mitigado pela replicação planejada para Sprint 3.
- **Cuidados:** Connection strings devem ser injetadas por variável de ambiente; **nenhum serviço deve receber credenciais de outro database**.
- **Evolução planejada:** Caso a escala exija isolamento físico futuro, a migração para clusters separados é viável sem alteração de código (apenas mudança de string de conexão).

### Alternativas Rejeitadas

- **Banco de dados compartilhado (shared schema):** Viola o princípio de desacoplamento de dados de microsserviços — cria acoplamento implícito via tabelas.
- **3 servidores PostgreSQL distintos:** Correto arquiteturalmente, mas prematuro para Sprint 1; aumenta dívida operacional sem benefício real neste estágio.

---

## ADR-004: Redis para Distributed Locking na Reserva de Estoque

**Status:** Aceito

### Contexto

O requisito central do sistema é evitar que dois terminais reservem simultaneamente
o último item em estoque. O `servico-estoque` pode receber chamadas gRPC concorrentes
para o mesmo `item_id`. Uma operação de leitura-modificação-escrita no PostgreSQL
sem coordenação adicional cria uma race condition clássica.

### Decisão

O `servico-estoque` implementará **distributed locking com Redis** usando o padrão
**SET NX EX** (equivalente ao algoritmo Redlock simplificado para single node):

```
SET lock:estoque:{item_id}  {request_uuid}  NX EX 5
```

- `NX` garante que apenas uma requisição adquira o lock por vez
- `EX 5` garante que o lock expire automaticamente em caso de crash do serviço
- O valor `{request_uuid}` garante que apenas o dono do lock possa liberá-lo (evita liberação acidental por outro processo)

### Justificativa

| Critério | Redis `SET NX EX` | PostgreSQL `SELECT FOR UPDATE` | Mutex em memória |
|---|---|---|---|
| **Distribuído** | ✅ Funciona entre múltiplas instâncias | ✅ Funciona via DB | ❌ Local ao processo |
| **Performance** | ✅ < 1 ms por operação | ⚠ Adiciona latência de transação | ✅ Nanoseconds |
| **Auto-release em crash** | ✅ TTL automático | ✅ Rollback automático | ❌ Lock preso |
| **Sem acoplamento extra** | ✅ Redis já usado | ✅ PostgreSQL já usado | ✅ Sem dependência |
| **Simplicidade de rollback** | ✅ TTL expira | ⚠ Requer transação explícita | ✅ Simples |
| **Escala horizontal do serviço** | ✅ Funciona | ✅ Funciona | ❌ Não funciona |

O Redis já faz parte da infraestrutura (declarado no `docker-compose.yml`), eliminando
dependência adicional.

### Consequências

- **Positivas:** Exclusão mútua garantida sem impacto no esquema do PostgreSQL; TTL previne deadlocks permanentes.
- **Negativas:** Adiciona um hop de rede (Redis) no caminho crítico de reserva; se o Redis estiver indisponível, reservas são bloqueadas.
- **Mitigação de indisponibilidade do Redis:** Falhar fechado (fail closed) — não degradar para `SELECT FOR UPDATE` de forma isolada por instância, pois instâncias sem Redis poderiam reservar o mesmo item que outra com Redis ainda ativo. A consistência é garantida pela condição transacional no PostgreSQL (Sprint 2+).
- **Cuidado de implementação:** A liberação do lock deve verificar que o `request_uuid` ainda é o dono antes de executar `DEL` — usar Lua script atômico:
  ```
  if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
  end
  ```
- **Renovação de lease (Sprint 3):** o TTL curto protege contra crash, mas uma seção crítica mais longa que o TTL expiraria o lease no meio da transação e outra instância entraria na mesma seção. Para fechar essa janela, o `servico-estoque` renova o TTL a cada `TTL/3` com um `PEXPIRE` condicionado ao `request_uuid` do dono e reconfere a posse imediatamente antes do `COMMIT` — se o lease foi perdido, faz rollback e devolve `ESTOQUE_BLOQUEADO`. A garantia de não vender o último item continua sendo do `UPDATE` condicional no PostgreSQL; o lock (com renovação) é o que evita trabalho concorrente e mantém a exclusão mútua durante toda a seção crítica.
- **Detalhamento do modelo de consistência:** invariantes, cenários de falha, o que cada mecanismo garante (e não garante) e limitações em [`docs/consistencia-exclusao-mutua.md`](consistencia-exclusao-mutua.md).

### Alternativas Rejeitadas

- **`SELECT FOR UPDATE` no PostgreSQL:** Viável, mas mantém a transação aberta durante toda a operação, aumentando o tempo de lock no banco e reduzindo throughput sob alta concorrência.
- **Mutex em memória do processo:** Não funciona quando o `servico-estoque` escala horizontalmente para múltiplas réplicas.
- **Redlock (multi-node):** Mais robusto para produção, mas adiciona complexidade desnecessária na Sprint 1 com ambiente single-node.

---

## ADR-005: AWS SQS para Mensageria Assíncrona de Eventos

**Status:** Aceito

### Contexto

Após a criação de um pedido ou atualização de estoque, outros subsistemas futuros
(notificações, analytics, relatórios) precisarão ser informados. Essas operações
**não devem bloquear** o fluxo principal de criação de pedido. Um mecanismo de
desacoplamento assíncrono é necessário.

### Decisão

O sistema utilizará **AWS SQS (Simple Queue Service)** como broker de mensagens para
eventos de domínio não-críticos. Os produtores publicam e esquecem; consumidores
processam em seu próprio ritmo.

Filas definidas na Sprint 1:

| Fila | Tipo | Produtor | Retenção |
|---|---|---|---|
| `caixanamao-pedidos-criados` | Standard | servico-pedidos | 4 dias |
| `caixanamao-estoque-atualizado` | Standard | servico-estoque | 4 dias |

> **Garantia de entrega:** Filas Standard entregam **pelo menos uma vez** e **sem garantia de ordem**.
> Consumidores futuros devem implementar idempotência via `event_id` único para evitar
> processamento duplicado em caso de redelivery.

### Justificativa

| Critério | AWS SQS | Apache Kafka | RabbitMQ |
|---|---|---|---|
| **Operação** | ✅ Gerenciado pela AWS | ❌ Auto-hospedado | ❌ Auto-hospedado |
| **Configuração** | ✅ Mínima | ❌ Cluster complexo | ⚠ Moderada |
| **Custo inicial** | ✅ Free tier generoso | ❌ Infraestrutura própria | ⚠ Container adicional |
| **Durabilidade** | ✅ Replicação automática | ✅ Alta (configurável) | ✅ Alta |
| **Replay de mensagens** | ❌ Sem replay nativo | ✅ Replay por offset | ❌ Sem replay |
| **Throughput** | ✅ Suficiente para o cenário | ✅ Muito alto | ✅ Alto |
| **Integração Python** | ✅ `boto3` (SDK oficial) | ⚠ `confluent-kafka` | ⚠ `pika` |

Para o volume de pedidos de vendedores ambulantes, o throughput do SQS é mais que
suficiente. A ausência de infraestrutura própria para gerenciar reduz significativamente
a carga operacional da equipe nas Sprints iniciais.

### Consequências

- **Positivas:** Sem infraestrutura de broker para operar; falha no SQS não impede criação de pedidos (fire-and-forget); integração via `boto3` com credenciais via variável de ambiente.
- **Negativas:** Sem suporte a replay de eventos (consumidores que ficaram offline perdem mensagens após 4 dias de retenção); lock-in com AWS.
- **Limitação de ambiente local:** Em desenvolvimento local, usar **LocalStack** para emular SQS sem custo e sem acesso à AWS real.
- **Evolução:** Se replay de eventos se tornar requisito (auditoria completa), migrar para Amazon Kinesis ou avaliar Kafka na Sprint 5.

### Alternativas Rejeitadas

- **Apache Kafka:** Replay e alta durabilidade são atraentes, mas exige configuração de cluster Zookeeper/KRaft, aumentando a complexidade operacional além do necessário para Sprint 1.
- **RabbitMQ:** Mais simples que Kafka, mas ainda requer um container adicional e configuração de exchanges/bindings; sem replay.
- **Chamadas REST síncronas para notificar subsistemas:** Cria acoplamento temporal — se o subsistema de notificação estiver indisponível, o pedido falha. Inaceitável.

---

## ADR-006: Padrão UUID para Rastreio Distribuído de Transações e Logs

**Status:** Aceito

### Contexto

Com a execução concorrente de múltiplos terminais móveis e a interação entre microsserviços
via REST (`servico-pedidos`), gRPC (`servico-estoque`) e mensageria assíncrona (`AWS SQS`),
rastrear o fluxo de uma transação distribuída nos logs é desafiador. Quando ocorre uma falha
na reserva, timeout ou compensação, correlacionar os eventos emitidos por diferentes
componentes exige um identificador único transversal que perpasse todas as camadas de
transporte sem poluir os modelos de domínio.

### Decisão

Adotar o padrão de identificação **UUID (RFC 4122 v4)** como rastreador unificado de
transações e requisições distribuídas em todos os microsserviços:

1. **Pares de Rastreio (`correlation_id` e `request_id`):**
   - `correlation_id`: identifica a unidade lógica da transação de negócio de ponta a ponta
     através de fronteiras de serviço (HTTP → gRPC → SQS);
   - `request_id`: identifica a requisição individual (salto de rede) em cada microsserviço.

2. **Propagação na Borda REST (HTTP):**
   - Middleware ASGI `CorrelationMiddleware` em `servico-pedidos` (e health do `servico-estoque`);
   - Captura `X-Correlation-ID` do cliente se enviado (validando se é um UUID válido); caso
     ausente, tenta adotar `X-Request-ID` como correlation id (se for um UUID válido); se o
     valor escolhido estiver malformado, ou nenhum estiver presente, gera um novo UUIDv4 aleatório;
   - Gera (ou preserva, se válido) um `X-Request-ID` para o salto e o ecoa na resposta;
   - Injeta ambos os cabeçalhos nas respostas HTTP e expõe via CORS (`expose_headers`).

3. **Propagação Interna Síncrona (gRPC):**
   - `EstoqueClient` em `servico-pedidos` propaga `x-correlation-id` e `x-request-id` como
     metadados de invocação HTTP/2;
   - `CorrelationServerInterceptor` em `servico-estoque` intercepta chamadas RPC, popula as
     `contextvars` da corrotina correspondente e devolve os mesmos identificadores em
     `trailing_metadata`.

4. **Propagação Assíncrona (AWS SQS):**
   - Produtores SQS incluem `correlation_id` e `request_id` no corpo do payload JSON do
     evento (`PedidoCriado`, `EstoqueAtualizado`) e nos `MessageAttributes` da mensagem
     (permitindo filtragem sem deserialização).

5. **Logs Contextualizados e Unificados:**
   - Variáveis assíncronas `contextvars.ContextVar` isoladas por corrotina;
   - `CorrelationLogFilter` injeta `correlation_id` e `request_id` no `LogRecord` de todos os
     loggers da aplicação;
   - Formato padrão unificado:
     `%(levelname)s | %(name)s | [corr=%(correlation_id)s req=%(request_id)s] | %(message)s`.

### Justificativa

| Critério | UUID (ContextVars + Headers) | OpenTelemetry / Jaeger SDK | Parâmetro explícito em métodos |
|---|---|---|---|
| **Overhead de CPU/RAM** | ✅ Desprezível (< 10 µs) | ⚠ Elevado em t3.micro | ✅ Baixo |
| **Complexidade operacional** | ✅ Zero infra extra | ❌ Exige collector/daemon | ✅ Zero infra |
| **Acoplamento de código** | ✅ Transparente (middleware/interceptor) | ⚠ Alto (instrumentação pesada) | ❌ Invasivo em todo método |
| **Integração multi-transporte**| ✅ HTTP, gRPC e SQS unificados | ⚠ Requer plugins específicos | ❌ Manual em cada payload |
| **Compatibilidade de logs** | ✅ Qualquer agregador (CloudWatch/Loki) | ✅ Padrão OpenTelemetry | ⚠ Inconsistente |

### Consequências

- **Positivas:** Logs agregados podem ser filtrados instantaneamente por `corr=<uuid>` para
  reconstruir toda a jornada do pedido (HTTP → gRPC → Banco → SQS); diagnóstico de
  falhas concorrentes simplificado; zero alteração estrutural no contrato `.proto`.
- **Negativas:** Requer disciplina na criação de threads ou tarefas em background para não
  perder o contexto (mitigado pelo uso de `asyncio.to_thread` e passagem explícita quando
  necessário).
- **Validação:** Cobertura de testes unitários e de integração validando round-trip de
  headers HTTP, trailing metadata gRPC e atributos SQS.

### Alternativas Rejeitadas

- **Integração com OpenTelemetry / Jaeger:** Muito poderosa, mas adiciona overhead de
  dependências pesadas e consumo de memória que violariam a restrição de execução da
  instância AWS `t3.micro` (1 GB RAM com swap) já estabelecida para o projeto.
- **IDs sequenciais / timestamps:** Inviáveis para sistemas distribuídos com múltiplos
  nós independentes sem um serviço central de coordenação (risco de colisão).

---

## ADR-007: Replicação Streaming Assíncrona com Hot Standby e Promoção Manual

**Status:** Aceito
**Sprint:** 3 — issue #11

### Contexto

O ADR-003 concentra os três databases lógicos em um único cluster PostgreSQL 16. A decisão
reduziu o custo operacional, mas deixou explícito o trade-off: o cluster é **ponto único de
falha** para todos os serviços. A Sprint 3 exige replicação master/slave para aumentar a
disponibilidade e preservar a consistência dos dados.

O ambiente de referência é uma instância `t3.micro` (1 GB de RAM, com swap) no AWS Academy
Sandbox, que é destruída ao fim de cada sessão. Qualquer solução precisa ser reproduzível via
Docker Compose, não pode depender de infraestrutura gerenciada e deve caber nessa restrição.

### Decisão

Adotar **replicação física por streaming** entre dois containers da mesma imagem
`postgres:16`:

- **`postgres`** — primário; recebe todas as escritas; `wal_level=replica`,
  `max_wal_senders=10`, `max_replication_slots=10`, `wal_keep_size=512MB`,
  `max_slot_wal_keep_size=2GB`, `hot_standby=on`.
- **`postgres-replica`** — hot standby em recovery contínua; `pg_basebackup` inicial com
  **slot físico** `caixanamao_replica`; `hot_standby_feedback=on`; somente leitura.
- **`replicacao-init`** — serviço one-shot idempotente que cria o papel `replicator`
  (`LOGIN REPLICATION`, senha em `REPLICATION_PASSWORD`) e o slot físico. Roda a cada
  `docker compose up` e torna o setup reproduzível em volumes novos **e antigos**.
- **Autenticação** — apenas SCRAM-SHA-256; a regra de `pg_hba` para a rede do Compose é
  garantida pelo entrypoint do primário, porque `pg_hba.conf` não é editável por SQL.

A replicação é **assíncrona** e o failover é **manual**. Os microsserviços continuam
apontando para o primário — nenhuma string de conexão mudou nesta issue.

### Justificativa

| Critério | Streaming assíncrona (escolhida) | Streaming síncrona | Replicação lógica |
|---|---|---|---|
| **Complexidade operacional** | ✅ Baixa (2 containers, 1 imagem) | ⚠ Média (gerenciar quórum de standby) | ⚠ Alta (publicações por tabela, schema não replicado) |
| **Disponibilidade de escrita** | ✅ `COMMIT` não depende da réplica | ❌ Réplica fora ⇒ escrita bloqueia/falha | ✅ Igual à assíncrona |
| **RPO** | ⚠ > 0 (janela de WAL não enviado) | ✅ 0 (confirmação no standby) | ⚠ > 0 |
| **Consistência da cópia** | ✅ Física, bloco a bloco | ✅ Física | ⚠ Só tabelas publicadas |
| **Cabe em `t3.micro`** | ✅ ~2 processos PostgreSQL | ✅ Idem, porém mais sensível a latência | ⚠ Overhead de decodificação |
| **Pronto para failover** | ✅ Basta promover | ✅ Basta promover | ⚠ Exige repontar assinaturas/consumidores |

A consistência forte do estoque (ADR-004) é preservada porque **toda escrita continua no
primário**: as transações `SELECT ... FOR UPDATE`/`UPDATE` condicional e o lock Redis não
mudam de lugar. A réplica é uma cópia para leitura e continuidade, não um segundo primário.

### Consequências

- **Positivas:** elimina a dependência de um único processo PostgreSQL para leitura e
  diagnóstico; fornece standby atualizado para promoção manual; setup 100 % Docker Compose,
  reproduzível em qualquer máquina; validação automatizada em
  `scripts/validar_replicacao.sh` (7 verificações, incluindo escrita replicada e réplica
  read-only).
- **Negativas:** RPO maior que zero (replicação assíncrona); RTO depende de operação manual;
  WAL pode ocupar até 2 GB no primário se a réplica ficar parada; re-clone necessário se o
  slot for invalidado; a réplica não é usada pelos serviços nesta issue, então não há ganho
  de throughput de leitura na aplicação ainda.
- **Cuidados:** não iniciar o primário antigo após uma promoção (split-brain); replicação
  física **não substitui backup**; atualizar `REPLICATION_PASSWORD` em `.env` (o
  `deploy.sh` já gera um segredo aleatório ao criar o arquivo).

### Alternativas Rejeitadas

- **Replicação síncrona como default:** daria RPO zero, mas acopla a disponibilidade de
  escrita à réplica. Com a réplica fora do ar, os `COMMIT` do primário bloqueiam ou falham
  — inaceitável para a stack de desenvolvimento, que deve subir só com o primário, e não
  resolve o ponto de falha, apenas o desloca. Fica registrada como evolução para produção.
- **Patroni/repmgr (failover automático):** exigiria consenso, quórum e um serviço extra de
  coordenação; complexidade e consumo de memória desproporcionais à instância `t3.micro` e
  ao escopo da Sprint 3.
- **Replicação lógica:** replicaria apenas tabelas publicadas, exigiria gerenciar
  publicações/assinaturas e não replicaria roles/schema; não entrega um standby pronto para
  assumir o cluster inteiro.
- **Serviços de banco gerenciado (RDS):** eliminariam a operação, mas contrariam o objetivo
  didático de configurar a replicação e o requisito de rodar no sandbox sem custo.

---

## ADR-008: Multi-Tenancy por Barraca, RBAC (`ADMIN`/`BARRACA`) e Identificação por `terminal_id`

**Status:** Aceito  
**Sprint:** 4 — issues #14, #50, #51, #52

### Contexto

O modelo inicial do CaixaNaMão tratava o inventário como um único estoque global compartilhado entre todos os vendedores. A evolução solicitada pelo professor de Sistemas Distribuídos introduz três necessidades reais de operação de comércio ambulante:

1. **Isolamento de estoque por barraca (Multi-Tenancy):** múltiplas barracas operam na mesma plataforma; vendedores da mesma barraca (ex: Carlos e Eduardo na *Barraca 01*) compartilham o **mesmo login/senha** e o mesmo estoque da barraca, enquanto outra barraca (ex: Luan na *Barraca 02*) utiliza outro login e enxerga exclusivamente o próprio estoque.
2. **Distinção física de aparelhos sob login compartilhado:** mesmo usando o mesmo login da barraca, dois celulares da mesma barraca precisam ser distinguidos individualmente para receber cotas offline independentes sem colisão.
3. **Login Mestre (`ADMIN`):** necessidade de um perfil administrativo enxuto para cadastrar/gerenciar barracas e credenciais, além de recuperar cotas de estoque presas em celulares descarregados ou inativos (*Escrow Recovery*).

### Decisão

Adotar **Multi-Tenancy lógico por coluna discriminadora (`barraca_id`)** combinado com **RBAC via JWT (`ADMIN` | `BARRACA`)** e **identificação de dispositivo cliente por `terminal_id` (UUIDv4)**:

1. **Payload JWT e RBAC (`servico-autenticacao` — Issue #14):**
   - O token JWT (`HS256`) passa a carregar `sub` (UUID da credencial), `role` (`"ADMIN"` ou `"BARRACA"`) e `barraca_id` (UUID da barraca quando `role == "BARRACA"`, `null` quando `"ADMIN"`).
   - O `servico-pedidos` valida o JWT localmente via `JWT_SECRET` e extrai `barraca_id` diretamente do token assinado — clientes com `role == "BARRACA"` nunca podem informar ou sobrescrever `barraca_id` via payload/query.

2. **Isolamento de Dados e Locks por Tenant (`barraca_id` — Issues #50 e #51):**
   - As tabelas `itens`, `movimentacoes`, `cotas_terminais` (`estoque_db`) e `pedidos` (`pedidos_db`) incluem a coluna `barraca_id UUID NOT NULL`.
   - A chave de exclusão mútua distribuída no Redis (ADR-004) passa a ser escopada por barraca:
     ```text
     SET lock:estoque:{barraca_id}:{item_id} {request_uuid} NX EX 5
     ```
     Isso evita contenção cruzada (*noisy neighbor*): uma reserva na *Barraca 01* jamais bloqueia operações simultâneas na *Barraca 02*.

3. **Identidade de Dispositivo (`terminal_id`):**
   - No primeiro acesso, cada navegador/aparelho gera localmente um `terminal_id` (`UUIDv4` via `crypto.randomUUID()`) e o persiste no `IndexedDB`/`localStorage`.
   - Mesmo que dois vendedores da mesma barraca usem a mesma credencial de login (`barraca_id` idêntico no JWT), cada aparelho envia seu `terminal_id` próprio nas chamadas de alocação de cota e sincronização offline.

4. **Escopo Enxuto do Login Mestre (`ADMIN`):**
   - Rotas administrativas protegidas por `role == "ADMIN"` no `servico-autenticacao` (`/auth/admin/barracas` para criar barraca/login, ativar/desativar acesso e resetar senha) e no `servico-pedidos` (`/admin/barracas/{barraca_id}/cotas` para visualizar cotas por `terminal_id` e revogar/reabsorver cotas presas de terminais quebrados ou inativos).

### Justificativa

| Critério | Coluna `barraca_id` (Shared Schema por DB lógico) | Um Database/Schema PostgreSQL por Barraca | Login Individual por Vendedor |
|---|---|---|---|
| **Consumo de RAM na `t3.micro`** | ✅ Zero overhead de conexões/pools extras | ❌ Multiplica pools e catálogos no PG | ✅ Baixo |
| **Aderência ao modelo real da barraca** | ✅ Login único da barraca + `terminal_id` automático | ✅ Isolamento físico | ❌ Exige cadastrar cada ajudante temporário |
| **Simplicidade de Migrations (Alembic)** | ✅ 1 migration única para todas as barracas | ❌ Rodar migrations em $N$ schemas | ✅ Simples |
| **Isolamento de concorrência no Redis** | ✅ Lock granular `lock:estoque:{barraca_id}:{item_id}` | ✅ Idem | ✅ Idem |

### Consequências

- **Positivas:** Isolamento completo entre barracas sem aumentar o consumo de memória na `t3.micro`; login compartilhado simplifica a operação em campo pelos ambulantes enquanto o `terminal_id` garante rastreabilidade e isolamento de cota por celular; o `ADMIN` resolve cenários reais de perda/bateria arriada de aparelho via *Escrow Recovery*.
- **Negativas:** Todas as queries do `servico-estoque` e `servico-pedidos` devem obrigatoriamente incluir `WHERE barraca_id = :barraca_id` (garantido por testes de isolamento multi-tenant).

### Alternativas Rejeitadas

- **Database ou Schema PostgreSQL separado por barraca:** inviável para criação dinâmica de barracas pelo `ADMIN` em runtime dentro de uma `t3.micro` de 1 GB RAM.
- **IAM externo (Keycloak / Cognito):** Keycloak consumiria > 512 MB de RAM na EC2 (causando OOM Killer), e Cognito adicionaria complexidade externa desnecessária quando o `servico-autenticacao` em FastAPI + HS256 já faz parte da arquitetura.

---

## ADR-009: Operação Offline-First via Padrão Escrow (Alocação de Cota por Terminal) e PWA com IndexedDB

**Status:** Aceito  
**Sprint:** 4 — issues #50, #51, #52, #53

### Contexto

Vendedores ambulantes frequentemente operam em locais com conectividade móvel intermitente ou inexistente (praias, estádios, eventos lotados). Pelo **Teorema CAP**, diante de uma partição de rede ($P$) entre o celular do vendedor e a nuvem, um sistema tradicional baseado apenas em reserva centralizada síncrona (modo **CP**, como o `CheckAndReserve` online do ADR-004) é obrigado a sacrificar a disponibilidade ($A$), impedindo o ambulante de vender enquanto estiver sem internet.

Por outro lado, se dois vendedores da mesma barraca vendessem livremente offline sobre o mesmo saldo total sem coordenação prévia (modo **AP** ingênuo), ocorreria **overbooking** (venda dupla do mesmo estoque físico) no momento da reconexão.

### Decisão

Adotar o **Padrão Escrow (Particionamento de Recursos / Alocação de Cota por Terminal)** no backend combinado com um **Progressive Web App (PWA) Offline-First** persistindo estado local em **`IndexedDB`**:

1. **Fase 1 — Alocação Online de Cota (`Pull` de Cota / `AlocarCotaTerminal`):**
   - Enquanto possui conexão, o terminal (`terminal_id`) solicita uma fatia do estoque disponível da sua barraca (`POST /estoque/cotas/alocar` → gRPC `AlocarCotaTerminal`).
   - O `servico-estoque` adquire o lock Redis `lock:estoque:{barraca_id}:{item_id}`, debita `itens.quantidade_disponivel` em transação ACID e transfere essa quantidade para a tabela `cotas_terminais (barraca_id, item_id, terminal_id, quantidade_alocada, expira_em)`.

2. **Fase 2 — Venda 100% Offline sem Conflito (Invariante Local de Escrow):**
   - Sem internet (Modo Avião), o PWA carrega via **Service Worker** e opera exclusivamente sobre a `cota_local_disponivel` armazenada no **`IndexedDB`** do aparelho.
   - Como a soma das cotas alocadas aos terminais $T_1, T_2, \dots, T_n$ nunca excede o estoque físico inicial da barraca ($\sum \text{cota}(T_i) + \text{disponível\_central} = \text{estoque\_total}$), **é matematicamente impossível ocorrer conflito ou venda dupla entre dois terminais da mesma barraca durante a operação offline**.
   - Cada venda offline gera localmente um `pedido_id` (**UUIDv4**) e é gravada na store `fila_vendas_offline` do `IndexedDB` com status `PENDENTE_SYNC`.

3. **Fase 3 — Sincronização em Lote Idempotente (`POST /pedidos/sincronizar-offline`):**
   - Ao recuperar a conexão, o PWA envia o lote de vendas pendentes para `POST /pedidos/sincronizar-offline`.
   - O `servico-pedidos` e o `servico-estoque` (`ConfirmarConsumoCota`) processam cada venda de forma **idempotente** usando o `pedido_id` (UUIDv4) como chave única no banco (`pedidos_db` e ledger `movimentacoes` do `estoque_db`). Se o mesmo lote for reenviado por instabilidade de rede, vendas já processadas retornam `SINCRONIZADO_ANTERIORMENTE` sem debitar a cota duas vezes.

4. **Fase 4 — Devolução Voluntária ou Recuperação Administrativa (`Escrow Recovery`):**
   - O próprio terminal pode devolver cota não vendida (`POST /estoque/cotas/devolver` → gRPC `DevolverOuRevogarCota`).
   - Caso um aparelho quebre ou fique sem bateria com cota presa, o `ADMIN` utiliza o painel de **Escrow Recovery** (`POST /admin/barracas/{barraca_id}/cotas/{terminal_id}/revogar`) para reabsorver a cota de volta ao `quantidade_disponivel` da barraca.

### Justificativa

| Critério | Padrão Escrow (Cotas por Terminal) + Batch Sync Idempotente | Venda Offline Otimista sem Cota (Last-Write-Wins / CRDT) | Bloqueio Total Offline (CP Puro) |
|---|---|---|---|
| **Prevenção de Overbooking (venda dupla)** | ✅ 100% garantida matematicamente | ❌ Falha (dois vendedores vendem o último item offline) | ✅ Garantida |
| **Disponibilidade Offline (Modo Avião)** | ✅ 100% disponível dentro da cota do aparelho | ✅ Disponível | ❌ Zero (app para de vender sem rede) |
| **Complexidade de implementação** | ✅ Baixa (reaproveita Redis Lock + PostgreSQL ACID) | ❌ Alta (resolução tardia de conflitos e estorno ao cliente) | ✅ Mínima |
| **Fundamentação em Sistemas Distribuídos** | ✅ Clássico (Escrow Transactions / Lease Partitioning — Tanenbaum & Steen) | ⚠ Consistência eventual com anomalia de negócio | ⚠ Apenas CP |

### Consequências

- **Positivas:** Resolve o dilema CAP no domínio de estoque combinando consistência forte na alocação da cota (CP online) com disponibilidade total na venda em campo (AP local dentro do limite de Escrow); demonstração prática clara em aula (Modo Avião no DevTools/celular).
- **Negativas:** Uma cota alocada a um terminal fica temporariamente indisponível para outros terminais da mesma barraca até ser consumida, devolvida ou revogada pelo `ADMIN` (trade-off inerente ao particionamento de recursos).

### Alternativas Rejeitadas

- **CRDTs complexos ou sincronização P2P (Bluetooth/WebRTC) entre celulares:** over-engineering incompatível com o prazo das Sprints 4/5 e desnecessário diante do Padrão Escrow.
- **Aplicativo nativo Android/iOS (React Native / Flutter):** exigiria toolchain de compilação mobile, distribuição de APK e mais memória; um **PWA** com `manifest.json`, `Service Worker` e `IndexedDB` entrega a mesma experiência offline instalável direto no navegador com custo operacional mínimo.

---

## ADR-010: Estratégia de Deploy do PWA em Contexto Seguro (HTTPS) e Otimização de Memória na AWS Academy (`t3.micro`)

**Status:** Aceito  
**Sprint:** 4 e 5 — issues #15, #18, #53, #54

### Contexto

O deploy da plataforma evoluída no ambiente **AWS Academy Learner Lab (Sandbox)** (`docs/deploy-aws.md`) enfrenta duas restrições técnicas severas:

1. **Exigência de Contexto Seguro (`HTTPS`) pelo Service Worker + IP Efêmero do Sandbox:**
   - Navegadores modernos bloqueiam o registro de `Service Worker` em origens HTTP puras fora de `localhost` (`http://54.x.x.x` falha com `SecurityError`).
   - No AWS Academy Sandbox, a instância EC2 é destruída ao fim de cada sessão e recebe um **novo IP público efêmero** a cada inicialização, inviabilizando DNS fixo ou emissão tradicional de certificado Let's Encrypt atrelado a domínio na EC2.
2. **Restrição Física de Memória da Instância `t3.micro` (1 GB RAM + 2 GB Swap):**
   - A instância já executa `postgres` (primário), `postgres-replica` (hot standby), `redis`, `servico-estoque`, `servico-pedidos`, `servico-autenticacao` e opcionalmente `localstack`.
   - Executar um servidor de desenvolvimento Node.js/Vite (`npm run dev`) na EC2 consumiria centenas de megabytes de RAM, acionando o **OOM Killer** do Linux e derrubando o cluster PostgreSQL.

### Decisão

Adotar uma arquitetura de deploy enxuta e 100% compatível com o AWS Academy Sandbox:

1. **Terminação HTTPS via AWS API Gateway + Contexto Seguro para o PWA (Issues #15, #18 e #54):**
   - As APIs REST (`servico-pedidos:8000` e `servico-autenticacao:8001`) são expostas sob **HTTPS válido nativo da AWS** através do **AWS API Gateway** (`https://<api-id>.execute-api.us-east-1.amazonaws.com`), que faz proxy HTTP para o IP público atual da EC2.
   - O **PWA** é servido em contexto seguro HTTPS (via **GitHub Pages / AWS S3 + CloudFront** ou container **`nginx:alpine` com TLS** na borda), possuindo um **campo/configuração em runtime da URL da API Backend** na tela de login. Assim, quando a EC2 ou o API Gateway mudar de endereço a cada sessão do Sandbox, basta informar a URL no PWA sem necessidade de rebuild.

2. **Container do PWA Estático com `nginx:alpine` (Multi-Stage / Zero-Node em Runtime — Issues #53 e #54):**
   - É **estritamente proibido** rodar `node` ou `npm run dev` na instância EC2 `t3.micro`.
   - O container `frontend-pwa` utiliza `nginx:alpine` (com build multi-stage caso haja etapa de empacotamento), servindo apenas arquivos estáticos (`HTML/CSS/JS`, `manifest.json`, `sw.js`) com consumo de memória entre **5 MB e 15 MB de RAM**.

3. **CORS Explícito e Isolamento de Loopback (`docker-compose.homolog.yml`):**
   - `servico-pedidos` e `servico-autenticacao` habilitam middleware de **CORS** configurável via `.env` (`CORS_ALLOWED_ORIGINS`), permitindo chamadas `https://` do PWA e expondo `X-Correlation-ID` e `X-Request-ID`.
   - No `docker-compose.homolog.yml`, bancos de dados (`postgres:5432`, `postgres-replica:5433`, `redis:6379`), `localstack:4566` e gRPC (`servico-estoque:50051`) permanecem estritamente restritos a **`127.0.0.1`**, expondo externamente apenas as portas HTTP/HTTPS de borda.

### Justificativa

| Critério | `nginx:alpine` Estático + AWS API Gateway HTTPS + URL Runtime | Node/Vite Dev Server na EC2 + HTTP Puro | Domínio Pago + Certbot Let's Encrypt na EC2 |
|---|---|---|---|
| **Consumo de RAM na `t3.micro`** | ✅ ~5–15 MB RAM (sem risco de OOM) | ❌ > 300 MB RAM (provoca OOM Killer no PG) | ✅ Baixo |
| **Service Worker fora de `localhost`** | ✅ Funciona (HTTPS válido de ponta a ponta) | ❌ Bloqueado pelo navegador em `http://<IP>` | ✅ Funciona |
| **Sobrevive ao IP efêmero do Sandbox** | ✅ Sim (sem rebuild, ajustável em segundos) | ⚠ Exige rebuild se IP hardcoded | ❌ Quebra a cada sessão + rate limit do Let's Encrypt |
| **Custo financeiro para a equipe** | ✅ R$ 0,00 (100% dentro do AWS Academy / GitHub) | ✅ R$ 0,00 | ❌ Exige compra e gestão de domínio DNS |

### Consequências

- **Positivas:** O Service Worker e o modo Offline-First funcionam em celulares reais e navegadores externos apontando para a nuvem da AWS; consumo de memória da `t3.micro` permanece estável e seguro dentro de 1 GB RAM + 2 GB Swap; zero custo extra e adaptação imediata ao IP efêmero do Sandbox.
- **Negativas:** A cada nova sessão do AWS Academy Sandbox, o operador deve atualizar o IP da EC2 na integração do API Gateway (ou informar a URL atualizada na tela de login do PWA), procedimento documentado e automatizado no runbook `docs/deploy-aws.md`.

### Alternativas Rejeitadas

- **Executar `npm run dev` (Vite/Node) diretamente na EC2 `t3.micro`:** rejeitado por alto consumo de RAM e CPU, colocando em risco a estabilidade do PostgreSQL primário e da réplica.
- **Servir o PWA apenas por IP HTTP puro (`http://<EC2_IP>`):** rejeitado porque a especificação W3C de Service Workers proíbe registro em origens não seguras fora de `localhost`, o que inviabilizaria a demonstração do modo Offline-First na nuvem.
- **Kubernetes (EKS / K3s) na `t3.micro`:** o control plane/kubelet sozinho consumiria quase toda a memória de 1 GB da instância; Docker Compose com `docker-compose.homolog.yml` atende com overhead mínimo.

---

## ADR-011: OAuth 2.0 (Authorization Code + PKCE) e Trilha de Auditoria Append-Only

**Status:** Aceito

**Sprint:** 5 — issues #62, #63 e #64

### Contexto

O caixa é operado por pessoas diferentes em uma mesma barraca (modelo multi-tenant da ADR-008), mas o login local compartilhado não preserva a autoria individual das ações. A disciplina exige autenticação OAuth 2.0 e rastreabilidade de quem executou cada operação. Ao mesmo tempo, a stack precisa continuar cabendo na `t3.micro` (1 GB RAM + 2 GB Swap), sem subir Keycloak ou outro Identity Provider local.

### Decisão

1. **OAuth 2.0 Authorization Code + PKCE (S256), com provedor externo:**
   - O PWA gera `code_verifier`/`code_challenge` com a Web Crypto API e chama `GET /auth/oauth/{provider}/login?code_challenge=...&code_challenge_method=S256&redirect_uri=...`.
   - O `servico-autenticacao` gera o `state` (256 bits), persiste `state + code_challenge + redirect_uri + expira_em` na tabela `oauth_states` (TTL de 10 min) e devolve `authorization_url`.
   - No callback, o servidor consome o `state` uma única vez, valida `S256(code_verifier) == code_challenge`, troca o `code` pelo token do provedor **no backend** e consulta o perfil. O `client_secret` nunca chega ao navegador.
   - Google e GitHub são suportados por configuração (`OAUTH_GOOGLE_*` / `OAUTH_GITHUB_*`); o vínculo padrão é `OAUTH_DEFAULT_BARRACA_ID`, e e-mails em `OAUTH_ADMIN_EMAILS` recebem `role=ADMIN`.

2. **JWT local enriquecido, sem chamada ao provedor no caminho crítico:**
   - O `servico-autenticacao` emite HS256 com `sub`, `role`, `barraca_id`, `email`, `nome`, `oauth_provider`, `auth_method`, `iat`, `exp` e `jti`.
   - O `servico-pedidos` continua validando a assinatura localmente (ADR-001/ADR-008); nenhuma venda ou sincronização offline depende de uma chamada ao Google/GitHub.

3. **Trilha de auditoria append-only (`audit_logs`):**
   - Cada evento registra ator (`usuario_id`, `actor_email`, `actor_nome`, `oauth_provider`, `role`), contexto (`barraca_id`, `terminal_id`, `servico_origem`), ação (`acao`), recurso (`recurso_tipo`, `recurso_id`), `correlation_id`/`request_id`, IP, `sucesso` e `detalhes` sanitizados.
   - O `servico-autenticacao` registra login local/OAuth, falhas, refresh e operações administrativas. Os serviços de pedidos e estoque enviam eventos ao endpoint interno `POST /audit/events` com `INTERNAL_AUDIT_TOKEN` (constant-time), e o PWA consulta `GET /audit/acoes`.
   - `GET /audit/acoes` aplica RBAC no servidor: `ADMIN` vê tudo; `BARRACA` vê somente o próprio `barraca_id` (a query tenta filtrar outra barraca e é ignorada).
   - A tabela não tem rotas de update/delete; a ORM bloqueia mutações e a migration instala um trigger PostgreSQL que rejeita `UPDATE`/`DELETE` (append-only de fato).

4. **Resiliência e orçamento de memória:**
   - A auditoria é best-effort para os serviços de negócio (#63): falha de auditoria não pode derrubar uma venda. O cliente usa timeout curto e loga `WARNING` sanitizado.
   - O fluxo usa `httpx` dentro do processo existente, sem container adicional; o consumo adicional é compatível com a `t3.micro`.

### Consequências

- **Positivas:** autoria individual verificável, JWT retrocompatível com o `servico-pedidos`, CSRF/PKCE validados no servidor, trilha imutável e consultável pelo PWA, sem Identity Provider pesado.
- **Negativas:** o primeiro login exige configuração da Redirect URI no console do provedor; contas locais de demonstração continuam existindo como fallback e devem ser tratadas como `oauth_provider=local`.
- **Operação:** `OAUTH_*` e `INTERNAL_AUDIT_TOKEN` são segredos de ambiente; `OAUTH_REDIRECT_URI`/allowlist precisam coincidir com a origem HTTPS do PWA.

### Alternativas Rejeitadas

- **Keycloak/Auth0 self-hosted na EC2:** consumo de memória incompatível com a `t3.micro` e complexidade operacional desnecessária para o escopo.
- **OAuth implícito ou sem PKCE:** o Authorization Code com PKCE é o fluxo recomendado para SPA/PWA; o implicit flow expõe tokens no fragmento da URL.
- **Guardar o `state` apenas em memória do processo:** inviabiliza múltiplos workers/restart e permite replay/CSRF; por isso o state é persistido no PostgreSQL com TTL e consumo one-time.
- **Auditoria síncrona no caminho de venda:** acoplaria a disponibilidade do caixa à do coletor de auditoria; a emissão é best-effort e o dado de negócio permanece no banco do serviço.



## ADR-012: Roadmap de evolução v2 (SaaS multi-loja, CI/CD, TLS 443 e HA)

**Status:** Proposto — planejamento de trabalho futuro
**Sprint:** pós-Sprint 5 — issue #73

### Contexto

A v1 entrega os contratos e invariantes da Sprint 5 (multi-tenancy por
`barraca_id`, Escrow offline-first, OAuth/PKCE, auditoria append-only e
replicação PostgreSQL) dentro das restrições do AWS Academy Sandbox
(`t3.micro`). Uma operação SaaS comercial exige organizações (`loja_id`),
autoatendimento, pipeline automatizado, TLS confiável na porta 443 e
desacoplamento do estado da instância única.

A issue #73 foi classificada explicitamente como **Roadmap / Trabalho Futuro
(v2)**. Implementá-la nesta entrega violaria a estabilidade dos contratos e das
migrations da Sprint 5.

### Decisão

1. Congelar a v1 acadêmica como baseline de contratos e evidências.
2. Registrar o roadmap v2 em [`docs/roadmap-v2.md`](roadmap-v2.md), com fases
   incrementais: identidade/migração, operadores+catálogo, CI/CD+TLS e HA.
3. Não implementar multi-tenancy de 3 níveis, certificado público, RDS,
   ElastiCache ou ALB nesta entrega; cada fase será uma issue própria com
   critérios de saída executáveis.
4. Manter `barraca_id` como fronteira de estoque/cotas/auditoria e adicionar
   `loja_id` apenas como fronteira administrativa na v2, com backfill e
   migration reversível.

### Consequências

- **Positivas:** evita uma mudança de arquitetura incompatível com a entrega
  acadêmica; deixa o caminho de produção explícito e revisável.
- **Negativas:** a v2 não estará pronta após esta PR; custos e esforço de
  RDS/ElastiCache/ACM precisam de uma sessão AWS apropriada.
- **Operação:** a v1 continua sendo a referência de deploy e demonstração;
  o roadmap não altera nenhum contrato em produção.

---

## ADR-013: Mensageria na entrada, SSE e auditoria assíncrona via SQS

**Status:** Aceito — Sprint 6 (issue #95, com auditoria da issue #96)
**Contexto:** o fluxo síncrono de criação de pedido mantém a reserva de estoque
consistente, mas acopla a latência do cliente ao worker de estoque, ao banco e
aos efeitos colaterais de notificação/auditoria. Em picos, a API precisa
absorver a fila sem transformar cada tentativa em uma chamada síncrona.

### Decisão

1. `POST /pedidos/async` valida o JWT/catálogo, deriva um `pedido_id`
   idempotente e publica um comando `CriarPedido` na fila Standard
   `caixanamao-comandos-pedidos`; a resposta é `202 Accepted` com
   `status_url`/`eventos_url`.
2. Um worker do `servico-pedidos` consome a fila com *long polling* e
   *competing consumers*, executa a reserva via gRPC e publica o evento final.
3. O cliente acompanha o pedido por SSE (`GET /pedidos/{id}/eventos`) com
   histórico compartilhado em Redis e fallback de polling; a conexão pode ser
   atendida por qualquer réplica.
4. A auditoria de pedidos/estoque é publicada na fila
   `caixanamao-auditoria-eventos`; o worker do `servico-autenticacao` grava
   `audit_logs` de forma idempotente por `event_id` antes do ACK.
5. Todas as filas são Standard, com retenção de 4 dias, DLQ e
   `maxReceiveCount=3`.

### Consequências

- **Positivas:** desacoplamento temporal, absorção de picos, retry/DLQ,
  cliente recebe `202` sem esperar banco/estoque, auditoria fora do caminho
  crítico.
- **Negativas:** o contrato é *at-least-once* (não exactly-once); consumidores
  precisam ser idempotentes; o estado final é eventual; SSE depende de Redis
  para atravessar réplicas e o worker precisa estar saudável para a fila drenar.
- **Operação:** o health do auth expõe `auditoria_sqs`; o health do pedidos
  expõe o worker; uma fila sem consumidor é uma falha observável, não uma venda
  duplicada.

---

## ADR-014: Réplicas horizontais, DNS dinâmico e orçamento de RAM na t3.micro

**Status:** Aceito — Sprint 6 (issues #92, #93 e #94)
**Contexto:** a stack precisa de duas réplicas por serviço para demonstrar
escala horizontal e continuidade, mas a EC2 `t3.micro` tem 1 GB de RAM e um
container não pode publicar a mesma porta do host duas vezes.

### Decisão

1. O overlay `docker-compose.replicas.yml` define duas réplicas de cada
   microsserviço (`REPLICAS_*`, default `2`), sem portas públicas
   (`ports: !override []`); o acesso externo é feito exclusivamente pelo
   `edge-tls`.
2. Migrations/seed são jobs one-shot (`pedidos-migrate`, `estoque-migrate`,
   `auth-migrate`) que terminam antes das réplicas; os serviços sobem com
   `RUN_MIGRATIONS=false`/`RUN_SEED_AUTH=false`.
3. O `servico-pedidos` usa target gRPC `dns:///servico-estoque:50051` com
   `grpc.lb_policy_name=round_robin`; o nginx da borda usa
   `resolver 127.0.0.11 valid=10s` e upstreams por variável para acompanhar o
   DNS do Compose.
4. Redis é compartilhado entre réplicas para locks, idempotência e histórico
   de SSE. Cada Uvicorn roda com `--workers 1` e pools reduzidos; os limites
   padrão são `mem_limit: 160m`/`memswap_limit: 320m`, com PostgreSQL em
   `shared_buffers=48MB`.
5. O CI valida `docker compose config` nas combinações de overlays, mas a
   evidência de memória/failover é feita pelo runbook com `docker stats` e
   `scripts/demo_sprint6.sh`.

### Consequências

- **Positivas:** escala horizontal por serviço, sem colisão de portas; a borda
  resolve novas réplicas sem recriar o nginx; estado de sessão não fica preso
  a uma instância.
- **Negativas:** a topologia consome mais RAM; o failover de aplicação não
  substitui a alta disponibilidade do banco; o balanceamento depende do DNS e
  da política gRPC; o script de demonstração precisa de stack saudável.
- **Limites:** a `t3.micro` é um alvo de demonstração, não uma capacidade de
  produção; RDS/ALB/ASG e failover automático continuam no roadmap v2.

---

## ADR-015: Unificação gRPC Pedidos ↔ Estoque e leitura na réplica

**Status:** Aceito — Sprint 6 (issues #91 e #96)
**Contexto:** o `servico-estoque` ainda expunha parte do reestoque por HTTP e a
réplica PostgreSQL era usada apenas para diagnóstico, apesar de a Sprint 6
precisar aliviar o primário em listagens/auditoria e manter um contrato único
entre Pedidos e Estoque.

### Decisão

1. O contrato `EstoqueService` passa a cobrir também `Reestocar`; o
   `servico-pedidos` chama esse RPC pelo mesmo canal gRPC das reservas/cotas.
   A porta HTTP `:8002` permanece apenas como health check em loopback, sem
   ser o caminho de negócio.
2. `DATABASE_READ_URL` é opcional e usa um engine separado quando configurado.
   `GET /pedidos` (pedidos) e `GET /audit/acoes` (autenticação) usam a sessão de
   leitura; login, refresh, criação, reserva e mutações continuam no primário.
3. URL vazia mantém o primário (compatibilidade); a URL preenchida mas
   indisponível **falha a leitura**, sem fallback automático.
4. O overlay de réplicas define `DATABASE_READ_URL` para os bancos
   correspondentes; a réplica é hot standby assíncrona e pode estar defasada.

### Consequências

- **Positivas:** um único contrato gRPC para a operação de estoque; menos
  acoplamento HTTP; alívio do primário em consultas tolerantes a lag.
- **Negativas:** a leitura pode ficar desatualizada; a indisponibilidade da
  réplica afeta listagens/auditoria; a promoção do PostgreSQL continua manual;
  `:8002` não pode ser reutilizada como API de negócio.
- **Operação:** health e métricas continuam no primário; o runbook deve testar
  explicitamente a réplica configurada e documentar o fallback como trabalho
  futuro.
