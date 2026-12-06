# Guia de Deploy e Homologação na AWS (EC2)

> **Projeto:** CaixaNaMao  
> **Sprints:** 2, 3, 4 e 5  
> **Issues:** #8, #15, #17, #18, #54 (ADR-007, ADR-009, ADR-010)  
> **Autor:** LuanCasDias (Luan Dias)  
> **Revisão técnica:** c4rlosfb / EduardoTenorioNunes  
> **Status:** Atualizado para Stack Completa + PWA (`nginx:alpine`) + Borda TLS  
> **Última atualização:** 2026-12-04  

---

## 1. Objetivo

Este documento cumpre a **Issue #8** da **Sprint 2**, definindo e registrando o procedimento operacional para o provisionamento do ambiente na AWS e o deploy inicial da stack de microsserviços do **CaixaNaMão** via Docker Compose.

O foco desta entrega é:
1. **Validar o pipeline de entrega e empacotamento em nuvem** dos containers (`servico-pedidos`, `servico-estoque`, `postgres`, `redis` e opcionalmente `localstack`);
2. **Homologar a comunicação externa** pela porta pública exposta do Serviço de Pedidos (REST);
3. **Garantir a postura de segurança mínima em nuvem**, isolando bancos de dados e canais internos de comunicação (gRPC) no loopback da instância.

---

## 2. Arquitetura e Postura de Segurança na Homologação

Para ambiente de nuvem, foi estabelecido um arquivo de composição especializado: `docker-compose.homolog.yml`.

### 2.1 Por que um override de homologação?
No arquivo de desenvolvimento local (`docker-compose.yml`), portas como PostgreSQL (`5432`), Redis (`6379`) e gRPC (`50051`) ficam expostas para facilitar testes rápidos pelo desenvolvedor. Em ambiente de nuvem, expor essas portas diretamente à internet configuraria uma grave falha de segurança.

O `docker-compose.homolog.yml` faz uso da diretiva `!override` (disponível no Docker Compose $\ge$ 2.24) para substituir as regras de porta:

| Serviço | Porta Interna | Ligação em Nuvem (`homolog`) | Limite RAM (`t3.micro`) | Acesso Externo (Internet) |
| :--- | :---: | :---: | :---: | :---: |
| **servico-pedidos** | `8000` | `0.0.0.0:8000` | `256 MB` (`--workers 1`) | **Liberado** (API REST pública / API Gateway) |
| **servico-autenticacao** | `8001` | `0.0.0.0:8001` | `224 MB` (`--workers 1`) | **Liberado** (JWT/RBAC / API Gateway) |
| **frontend-pwa** | `80` (`nginx:stable-alpine`) | `127.0.0.1:8081` | `32 MB` (~7–10 MB RSS) | **Bloqueado** (loopback/túnel SSH — não colide com `edge-tls:8080/8443`) |
| **servico-estoque** | `50051` (gRPC), `8002` (Health) | `127.0.0.1:50051`, `127.0.0.1:8002` | `224 MB` | **Bloqueado** (loopback apenas) |
| **postgres** (primário) | `5432` | `127.0.0.1:5432` | `256 MB` (`shared_buffers=64MB`) | **Bloqueado** (loopback apenas) |
| **postgres-replica** | `5432` | `127.0.0.1:5433` | `256 MB` (`shared_buffers=64MB`) | **Bloqueado** (loopback apenas) |
| **redis** | `6379` | `127.0.0.1:6379` | `64 MB` (`maxmemory 48mb`) | **Bloqueado** (loopback apenas) |
| **localstack** *(opcional)* | `4566` | `127.0.0.1:4566` | `512 MB` | **Bloqueado** (loopback apenas) |

> [!NOTE]
> Os serviços que escutam em `127.0.0.1` continuam perfeitamente acessíveis para a suíte de testes de integração e scripts executados dentro da própria instância EC2, mas ficam invisíveis para a internet.

---

## 3. Provisionamento da Instância na AWS (EC2)

### 3.1 Especificação da Instância
* **Ambiente:** AWS Academy / Free Tier
* **Região:** `us-east-1` (N. Virginia) ou `sa-east-1` (São Paulo).
* **Sistema Operacional (AMI):** `Ubuntu Server 24.04 LTS` ou `22.04 LTS` (x86_64).
* **Tipo de Instância:** `t3.micro` (2 vCPUs, 1 GB RAM — padrão obrigatório do AWS Academy).
  > [!WARNING]
  > Devido à restrição física de 1 GB de RAM da `t3.micro`, subir PostgreSQL, Redis e APIs juntos sem paginação de memória causará **OOM (Out of Memory) Killer**, derrubando o banco de dados. A criação de 2 GB de memória Swap é **estritamente obrigatória** antes de executar o deploy.
* **Armazenamento:** Mínimo de 16 GB SSD gp3.

> [!IMPORTANT]
> **Aviso importante — o ambiente é efêmero (AWS Academy Sandbox).**
> O laboratório opera em modo *sandbox*: **a instância EC2 é destruída ao final de cada sessão**, não apenas parada. Consequências práticas para quem for testar:
> - o **IP público muda a cada novo provisionamento** — nenhum endereço visto em prints, no corpo de PRs ou em mensagens da equipe deve ser tratado como fixo;
> - **sempre confira o novo IP no painel da AWS** (EC2 → Instâncias → *Public IPv4 address*) **antes** de rodar o `curl`, abrir o Swagger ou mexer no Security Group;
> - o deploy é refeito do zero a cada sessão: instância, Security Group, Swap (§4.3) e `bash scripts/deploy.sh`;
> - se precisar de um endereço estável durante a apresentação, provisione a instância com antecedência e mantenha a sessão aberta — associe um **Elastic IP** (quando a conta do laboratório permitir) ou utilize o DNS dinâmico via DuckDNS (**`caixanamao.duckdns.org`**), configurado na §5.3. Note que o DuckDNS opera com **TTL de 60 segundos**: um `curl` executado imediatamente após atualizar o registro ainda pode resolver temporariamente o IP antigo até o cache expirar.

### 3.2 Regras de Firewall (Security Group)
Crie um Security Group denominado `caixanamao-homolog-sg` contendo as seguintes regras de entrada (*Inbound Rules*):

| Tipo | Protocolo | Intervalo de Portas | Origem | Finalidade |
| :--- | :---: | :---: | :---: | :--- |
| **SSH** | TCP | `22` | `Meu IP /32` *(ou `0.0.0.0/0` se IP dinâmico)* | Acesso administrativo seguro via terminal |
| **Custom TCP** | TCP | `8000` | `0.0.0.0/0` | Acesso à API REST do Serviço de Pedidos (e proxy do API Gateway — Topologia A) |
| **Custom TCP** | TCP | `8001` | `0.0.0.0/0` | Acesso ao Serviço de Autenticação via AWS API Gateway (Topologia A) |

> [!IMPORTANT]
> Nenhuma outra porta (como `5432`, `5433`, `6379` ou `50051`) deve constar nas regras de entrada do Security Group.
> Para expor ambas as APIs em HTTPS único para o PWA Offline-First, consulte [`docs/api-gateway-aws.md`](./api-gateway-aws.md) e execute `scripts/configurar_api_gateway.sh`.

> [!TIP]
> **Topologia alternativa com borda TLS na instância (§7):** libere `8080` (redirect HTTP→HTTPS) e `8443` (HTTPS) e **remova** `8000`/`8001` do Security Group. Nessa topologia o único caminho externo é o TLS do nginx, que serve o PWA e faz proxy das APIs na mesma origem. As duas opções são **alternativas**: API Gateway **ou** borda TLS própria.

---

## 4. Passo a Passo de Instalação e Execução na EC2

### 4.1 Conexão SSH
A partir da sua máquina local, acerte as permissões da chave privada e conecte à instância:
```bash
chmod 400 caixanamao-key.pem
ssh -i "caixanamao-key.pem" ubuntu@<IP-PUBLICO-DA-EC2>
```

### 4.2 Instalação dos Pré-requisitos (Docker e Docker Compose v2)
```bash
sudo apt-get update && sudo apt-get install -y docker.io docker-compose-v2 git curl
sudo usermod -aG docker ubuntu
```
*(Efetue logout com `exit` e reconecte via SSH para ativar as permissões de grupo do Docker sem necessidade de `sudo`).*

### 4.3 Criação Obrigatória de Swap (2GB)
Logo após a instalação das dependências e **antes** de rodar o deploy, ative o Swap de 2 GB para evitar o OOM Killer na `t3.micro`:
```bash
# Criação de Swap de 2GB para evitar OOM Killer na t3.micro
sudo fallocate -l 2G /swapfile
sudo chmod 600 /swapfile
sudo mkswap /swapfile
sudo swapon /swapfile
```
*(Persistir o Swap após reboot é recomendado — use `echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab`.)*

> [!IMPORTANT]
> Com o `restart: unless-stopped` do override de homologação, os containers sobem sozinhos após um reboot da instância — e sem o Swap persistido essa subida automática pode acionar o OOM Killer. Persista o Swap antes de considerar o ambiente pronto.

### 4.4 Clonagem do Repositório e Checkout
```bash
git clone https://github.com/c4rlosfb/CaixaNaMao.git
cd CaixaNaMao
git checkout dev
```

> [!NOTE]
> Os artefatos de homologação (`docker-compose.homolog.yml` e `scripts/deploy.sh`) passam a fazer parte da `dev` com este PR. Enquanto ele não estiver mergeado, use a própria branch do PR: `git checkout feat/issue-8-deploy-aws`.

---

## 5. Execução do Deploy Automatizado

O deploy é gerenciado pelo script [`scripts/deploy.sh`](../scripts/deploy.sh), que realiza todo o ciclo de vida da homologação:

```bash
bash scripts/deploy.sh
```

### 5.1 O que o script executa automaticamente:
1. **Valida versões** do Docker e Docker Compose (garantindo compatibilidade com Compose v2);
2. **Verifica o Swap de 2 GB na `t3.micro`:** alerta se o Swap ativo for menor que `1900 MB` (ou cria/ativa `/swapfile` de 2 GB automaticamente quando executado com `--criar-swap`);
3. **Gera segredos criptográficos e CORS:** se não houver um `.env`, cria-o a partir de `.env.example` populando `POSTGRES_PASSWORD`, `PEDIDOS_DB_PASSWORD`, `ESTOQUE_DB_PASSWORD`, `AUTH_DB_PASSWORD`, `REPLICATION_PASSWORD` e `JWT_SECRET` com strings aleatórias de 48 caracteres hexadecimais; quando `--pwa-origin <URL>` é informado, inclui a origem HTTPS em `CORS_ALLOWED_ORIGINS`;
4. **Sobe os microsserviços e o PWA:** executa o build dos containers combinando `docker-compose.yml` e `docker-compose.homolog.yml` (ou também `docker-compose.tls.yml` quando executado com `--tls`), com limites de memória, `--workers 1` e Redis em `noeviction` (ADR-004);
5. **Polling de integridade (Health Check):** aguarda `:8000/health` (pedidos), `:8001/health` (autenticação), `:8002/health` (estoque) e `:8081/healthz` (PWA em loopback) — ou `:8080/edge-health` com `--tls` — responderem com HTTP 200 (timeout de 240 segundos);
6. **Resolução de IP:** consulta o serviço de metadados da AWS (IMDSv2 com fallback) e exibe as URLs de teste, o comando do API Gateway e os comandos de auditoria de memória.

### 5.2 Comandos Úteis do Script
* **Criar Swap automaticamente (se ausente) e já configurar CORS para o PWA em HTTPS:**
  ```bash
  bash scripts/deploy.sh --criar-swap --pwa-origin https://<usuario>.github.io
  ```
* **Subir incluindo o LocalStack (para testes com AWS SQS):**
  ```bash
  SERVICOS="postgres replicacao-init postgres-replica redis servico-estoque servico-autenticacao servico-pedidos frontend-pwa localstack" bash scripts/deploy.sh
  ```
* **Derrubar a stack completa:**
  ```bash
  bash scripts/deploy.sh --down
  ```

### 5.3 Inicialização Automática no Boot (Auto-Start via systemd)
Para que a stack de containers inicie de forma transparente e 100% autônoma toda vez que a instância EC2 for ligada ou reiniciada (eliminando a necessidade de subir manualmente via SSH):

1. **Pré-requisitos obrigatórios:**
   - Ter executado `bash scripts/deploy.sh` pelo menos uma vez para gerar o arquivo `.env` na raiz do repositório (`ConditionPathExists` exige `.env` presente);
   - Docker Compose **$\ge$ 2.24** (necessário para a diretiva `!override` do `docker-compose.homolog.yml`).
2. **Instalação do serviço:**
   ```bash
   bash scripts/setup_autostart.sh
   ```
   O instalador preenche automaticamente usuário e diretório do clone na unit, copia para `/etc/systemd/system/caixanamao.service`, executa `systemctl enable --now` e valida a unit.
3. **Funcionamento:**
   - O serviço `caixanamao.service` aguarda o daemon do Docker e a conectividade de rede (`network-online.target`).
   - Define `COMPOSE_FILE=docker-compose.yml:docker-compose.homolog.yml` (mantendo exatamente o isolamento de portas em `127.0.0.1` e `PERMITIR_DEV_TOKENS=false`) e sobe os mesmos serviços do `deploy.sh` (sem `localstack`, preservando memória na `t3.micro`).
   - Quando `scripts/duckdns_update.sh` estiver configurado com `DUCKDNS_TOKEN` no `.env`, o `ExecStartPre` atualiza o domínio `caixanamao.duckdns.org` durante o boot.
4. **Diagnóstico e verificação:**
   ```bash
   sudo systemd-analyze verify /etc/systemd/system/caixanamao.service
   systemctl status caixanamao.service --no-pager
   journalctl -u caixanamao.service -n 50 --no-pager
   ```

### 5.4 DNS Dinâmico Automático via DuckDNS (Opcional)
Como o IP público da instância EC2 no AWS Academy Sandbox muda a cada sessão, o projeto disponibiliza [`scripts/duckdns_update.sh`](../scripts/duckdns_update.sh) e o instalador [`scripts/setup_duckdns.sh`](../scripts/setup_duckdns.sh):

1. **Defina o segredo apenas no `.env` local (nunca versionado):**
   Gere/rotacione seu token no painel do `duckdns.org` e adicione ao `.env` na raiz do repositório:
   ```dotenv
   DUCKDNS_DOMAIN=caixanamao
   DUCKDNS_TOKEN=<SEU-TOKEN-DUCKDNS>
   ```
2. **Instale o agendamento automático no `crontab` (`@reboot` e a cada 5 minutos):**
   ```bash
   bash scripts/setup_duckdns.sh
   ```
   *(Para remover as entradas do `crontab` futuramente: `bash scripts/setup_duckdns.sh --remove`.)*
3. **Atenção ao TTL:** O DuckDNS utiliza **TTL de 60 segundos**. Após uma troca de IP da instância, aguarde até 1 minuto caso o cliente ainda resolva o endereço anterior.

### 5.5 Estratégia HTTPS Fim a Fim para o PWA no AWS Academy Sandbox (ADR-010)
Service Workers e instalação PWA exigem **Contexto Seguro (HTTPS ou `localhost`)**, mas o IP público da EC2 no Sandbox muda a cada sessão. O fluxo fim a fim após cada novo provisionamento é:

1. **Suba a stack na nova EC2 com Swap + origem HTTPS do PWA no CORS:**
   ```bash
   bash scripts/deploy.sh --criar-swap --pwa-origin https://<seu-pwa-https>
   ```
2. **Atualize o destino do AWS API Gateway (borda HTTPS das APIs — Issue #15):**
   ```bash
   bash scripts/configurar_api_gateway.sh \
     --ec2-host <NOVO-IP-OU-DUCKDNS> \
     --pwa-origin https://<seu-pwa-https>
   ```
   O script preserva o `ApiId` (URL `https://<api-id>.execute-api.us-east-1.amazonaws.com` estável durante a sessão) e redireciona `/auth/*` e `GET /audit/acoes` (`:8001`) e `/pedidos/*`, `/produtos/*`, `/estoque/cotas/*`, `/admin/*` (`:8000`) com `overwrite:path`.
3. **Acesse o PWA em contexto seguro:**
   - **Produção/Demo em nuvem:** sirva os arquivos estáticos de `frontend-pwa/` via **GitHub Pages**, **AWS S3 + CloudFront** ou **Nginx com TLS** (Issue #18);
   - **Homologação rápida via túnel SSH** (sem abrir porta HTTP do PWA na internet):
     ```bash
     ssh -i caixanamao-key.pem -L 8080:127.0.0.1:8081 -L 8000:127.0.0.1:8000 -L 8001:127.0.0.1:8001 ubuntu@<IP-EC2>
     ```
     e abra `http://localhost:8080/` (contexto seguro reconhecido pelo navegador; o container `frontend-pwa` escuta em `127.0.0.1:8081` na EC2, sem conflitar com a borda `edge-tls:8080/8443` da §7).
4. **Configure a URL da API em runtime na tela inicial do PWA:**
   Informe `https://<api-id>.execute-api.us-east-1.amazonaws.com` no campo *URL da API*, clique em **Salvar URL** e **Testar /health** (nenhum IP fica hardcoded no build do PWA).

### 5.6 Configuração de OAuth 2.0 (PKCE) e Redirect URI HTTPS (Issue #64)
Para habilitar o login com **Google** ou **GitHub** no PWA com registro automático na trilha de auditoria (`GET /audit/acoes`):

1. **Cadastre a Redirect URI HTTPS** no painel do provedor apontando exatamente para a URL pública onde o `frontend-pwa/` está hospedado (ex.: GitHub Pages `https://<usuario>.github.io/CaixaNaMao/`, borda TLS `https://caixanamao.duckdns.org:8443/`, ou `http://localhost:8081/` / `http://localhost:8080/` em homologação local/túnel SSH):
   - **Google Cloud Console:** *APIs & Services → Credentials → Create Credentials → OAuth client ID (Web application)* → adicione a URL exata em **Authorized redirect URIs** e a origem em **Authorized JavaScript origins**.
   - **GitHub OAuth Apps:** *Settings → Developer settings → OAuth Apps → New OAuth App* → informe a URL do PWA em **Authorization callback URL**.
2. **Configure o `.env` na EC2 (nunca commite segredos no Git):**
   ```dotenv
   OAUTH_GOOGLE_CLIENT_ID=<seu-google-client-id>
   OAUTH_GOOGLE_CLIENT_SECRET=<seu-google-client-secret>
   OAUTH_GITHUB_CLIENT_ID=<seu-github-client-id>
   OAUTH_GITHUB_CLIENT_SECRET=<seu-github-client-secret>
   OAUTH_REDIRECT_URI=https://<usuario>.github.io/CaixaNaMao/
   OAUTH_ALLOWED_REDIRECT_URIS=https://localhost:8443/,http://localhost:8080/,http://localhost:8081/,http://127.0.0.1:8081/,https://<usuario>.github.io/CaixaNaMao/
   OAUTH_ADMIN_EMAILS=seu-email-admin@gmail.com
   OAUTH_DEFAULT_BARRACA_ID=aaaaaaaa-1111-1111-1111-111111111111
   CORS_ALLOWED_ORIGINS=http://localhost:8080,https://localhost:8443,https://<usuario>.github.io
   ```
   *(O `INTERNAL_AUDIT_TOKEN` é gerado automaticamente pelo `scripts/deploy.sh` ao criar ou atualizar um `.env` sem esse token.)*
3. **Atualize o AWS API Gateway** para rotear `/auth/*` e `GET /audit/acoes` para o `servico-autenticacao:8001` (mantendo `POST /audit/events` restrito à rede interna Docker) com CORS liberado para a origem do PWA:
   ```bash
   bash scripts/configurar_api_gateway.sh \
     --ec2-host <IP-OU-DUCKDNS> \
     --pwa-origin https://<usuario>.github.io
   ```

### 5.7 Serviço de Notificações e Filas AWS SQS (Issue #19)
O `servico-notificacoes` consome `caixanamao-pedidos-criados` e `caixanamao-estoque-atualizado` em background e expõe endpoints de diagnóstico **apenas em loopback (`127.0.0.1:8003`)** em homologação (`mem_limit: 192m`):

1. **Provisione as filas + DLQs no AWS SQS real (idempotente):**
   ```bash
   bash scripts/configurar_sqs.sh --region us-east-1
   ```
2. **Credenciais AWS na EC2:**
   - **Com IAM Role (`LabInstanceProfile`) com permissão SQS:** deixe `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN` e `SQS_HOMOLOG_ENDPOINT_URL` vazios no `.env` — o `boto3` utiliza a Role da instância automaticamente.
   - **No AWS Academy Sandbox sem permissão SQS na Role:** preencha `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` e `AWS_SESSION_TOKEN` (credenciais temporárias da sessão) no `.env` da EC2 (nunca commite no Git).
   - **Sem AWS SQS (emulação opcional com LocalStack):** suba com `--profile localstack` e defina `SQS_HOMOLOG_ENDPOINT_URL=http://localstack:4566`.
3. **Verifique o consumo e os alertas na EC2:**
   ```bash
   curl -s http://127.0.0.1:8003/health
   curl -s http://127.0.0.1:8003/metricas
   curl -s http://127.0.0.1:8003/notificacoes?limit=10
   ```

---

## 6. Roteiro de Validação e Evidências

Após o término da execução do script, realize os testes para comprovar a conclusão da issue:

### 6.0 Gate local de orquestração Docker

Antes de subir a stack, valide todas as combinações de compose (base, homologação,
TLS, demo e combinações) e a existência dos bind mounts:

```bash
bash scripts/validar_orquestracao_docker.sh
```

O comando falha se houver porta publicada em conflito, serviço essencial ausente,
bind mount inexistente ou divergência nas listas de deploy/systemd. Use
`--build` para incluir também o build das imagens da stack base. O detalhamento
está em [`docs/revisao-orquestracao-docker.md`](./revisao-orquestracao-docker.md).

### 6.1 Teste 1: Verificação Externa de Borda (Máquina Local)
Da sua estação de trabalho (fora da AWS):
```bash
# Se estiver usando DuckDNS, confirme que o hostname aponta para o IP atual da EC2:
dig +short caixanamao.duckdns.org

# Deve retornar HTTP 200 com status "ok"
curl http://<EC2_HOST>:8000/health
```

No seu navegador web:
* Acesse: `http://<EC2_HOST>:8000/docs` (substituindo `<EC2_HOST>` por `caixanamao.duckdns.org` ou pelo IP público atual da EC2)
* **Evidência:** Capture um print da tela do navegador com a documentação interativa Swagger/OpenAPI carregada a partir do endereço público da EC2.

### 6.2 Teste 2: Execução da Suíte de Integração (Na EC2)
Dentro da própria instância EC2 conectada via SSH:
```bash
sudo apt-get install -y python3-pip python3-venv
python3 -m venv .venv
source .venv/bin/activate
pip install -r tests/integracao/requirements.txt
pytest tests/integracao -q
```
* **Evidência:** Capture a saída do terminal com o resultado de **19 passed**, comprovando que os serviços interagem com o banco e o gRPC perfeitamente sob o runtime da nuvem.

### 6.3 Teste 3: Auditoria de Memória, OOM Killer e Isolamento de Portas (`t3.micro`)
Na instância EC2 com a stack completa em execução:
```bash
# 1. Confirmar 2 GB de Swap ativo e memória saudável
free -m

# 2. Conferir consumo por container (frontend-pwa deve ficar abaixo de 25 MB RAM)
docker stats --no-stream --format "table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.MemPerc}}"

# 3. Confirmar zero ocorrências de OOM Killer no kernel
dmesg | grep -i oom || echo "OK: nenhum evento de OOM Killer"

# 4. Confirmar isolamento de portas (5432, 5433, 6379, 50051 e 8081 apenas em 127.0.0.1)
ss -tulpn | grep -E ':(5432|5433|6379|50051|8000|8001|8002|8081)\b'

# 5. Confirmar headers de Service Worker e MIME do manifest no Nginx do PWA
curl -i http://127.0.0.1:8081/sw.js | head -n 15
curl -i http://127.0.0.1:8081/manifest.json | head -n 15
curl -i http://127.0.0.1:8081/healthz
```

---

## 7. Terminação TLS e Contexto Seguro do PWA (Sprint 4 — Issue #18)

### 7.1 Por que HTTPS é obrigatório (não é só "recomendado")

- As APIs de navegador **`Service Worker`** e **`Cache Storage`** só existem em **Contexto Seguro**: `window.isSecureContext === true` (HTTPS ou `localhost`). Servir o PWA por `http://<IP-EC2>` desabilita o modo offline-first inteiro.
- Página HTTPS chamando API HTTP é bloqueada pelo navegador como ***Mixed Content*** — login, cotas e sync offline morrem no console, mesmo com a API no ar.
- ADR-010 define a borda TLS; a Issue #15 entregou o **API Gateway HTTPS** para as APIs (`docs/api-gateway-aws.md`).

Duas topologias válidas (escolha uma, não some as duas):

| Topologia | PWA (estático) | APIs | Quando usar |
| :--- | :--- | :--- | :--- |
| **A — API Gateway** | hospedagem HTTPS (GitHub Pages / S3 + CloudFront) | `https://<api-id>.execute-api.us-east-1.amazonaws.com` (TLS gerenciado) | PWA publicado fora da EC2 |
| **B — Borda Nginx TLS** (`docker-compose.tls.yml`) | `https://<host>:8443` | `/auth`, `/pedidos`, `/produtos`, `/estoque`, `/admin`, `/health` **na mesma origem** | demo/homologação autocontida na EC2, sem depender do API Gateway |

### 7.2 Subindo a borda Nginx TLS (topologia B)

```bash
# 1) Certificado autoassinado — o SAN sempre inclui localhost e 127.0.0.1;
#    acrescente o host/IP da sessão atual da EC2 (o IP é efêmero).
bash scripts/gerar_certificado_tls.sh --host caixanamao.duckdns.org --ip <IP-EC2>

# 2) Suba a stack com a borda (homologação; só os serviços necessários)
docker compose -f docker-compose.yml -f docker-compose.homolog.yml \
               -f docker-compose.tls.yml up -d --build \
               postgres redis servico-estoque servico-pedidos servico-autenticacao edge-tls
```

O que o overlay `docker-compose.tls.yml` faz:

- adiciona o serviço `edge-tls` (`nginx:alpine`, ~5–10 MB de RAM), publicando **8080** (apenas redirect 301 → HTTPS e `/edge-health`) e **8443** (PWA + APIs);
- **recolhe `servico-pedidos:8000` e `servico-autenticacao:8001` para `127.0.0.1`** com `!override`: nenhum cliente externo consegue falar HTTP puro com os backends — o único caminho público é o TLS da borda;
- monta `frontend-pwa/` como estático do nginx (ajustar o PWA = só recarregar, sem rebuild) e `infra/nginx-tls/certs/` para os certificados (gitignored; se a pasta estiver vazia, o container gera um autoassinado na primeira subida);
- libera o CORS do `servico-autenticacao` para as origens HTTPS (`CORS_ALLOWED_ORIGINS`, default `https://localhost:8443,https://caixanamao.duckdns.org`).

> [!IMPORTANT]
> Na topologia B, ajuste o Security Group (§3.2): libere `8080` e `8443` e **remova** `8000`/`8001`. Manter as portas HTTP abertas anula o objetivo da issue — qualquer cliente poderia contornar o TLS.

### 7.3 O que a borda garante

- **TLS ≥ 1.2**: `ssl_protocols TLSv1.2 TLSv1.3` — TLS 1.0/1.1 recusados;
- **Cabeçalhos de segurança**: `Strict-Transport-Security`, `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`;
- **`sw.js` com `Cache-Control: no-cache`** (`expires -1`) — sem isso o PWA fica preso na versão antiga do Cache Storage;
- **Mesma origem** para página e API: o `fetch` do PWA vira *same-origin*, sem preflight CORS no caminho normal e sem Mixed Content;
- **Proxy preserva rastreabilidade**: `X-Correlation-ID`, `X-Request-ID`, `X-Terminal-ID`, `Idempotency-Key` e `Authorization` passam intactos, com `X-Forwarded-Proto: https`.

### 7.4 Verificação e evidências

```bash
# Verificação completa (redirect, headers, TLS 1.2/1.3, SW, APIs, preflight CORS)
bash scripts/verificar_tls.sh --url https://localhost:8443 \
                              --http-url http://localhost:8080 --insecure

# Contra a EC2 (certificado autoassinado)
bash scripts/verificar_tls.sh --url https://<host>:8443 --http-url http://<host>:8080 --insecure
```

Evidência de handshake TLS:

```bash
curl -vk https://localhost:8443/edge-health 2>&1 \
  | grep -E "SSL connection|TLSv1|subject:|issuer:"
```

Evidência de **Contexto Seguro** e **Service Worker** (DevTools → Console, com o PWA aberto):

```js
window.isSecureContext;                          // true
await navigator.serviceWorker.getRegistration(); // registration.active.state === "activated"
```

Suíte automatizada (opt-in, não roda sem a borda no ar):

```bash
TLS_EDGE_URL=https://localhost:8443 \
TLS_EDGE_HTTP_URL=http://localhost:8080 \
TLS_EDGE_INSECURE=1 \
  pytest tests/integracao/test_tls_edge.py -v
```

> [!NOTE]
> `GET/POST /estoque/cotas/*` e `POST /pedidos/sincronizar-offline` pertencem às issues #51/#52. Enquanto elas não entram, esses caminhos respondem **404 por HTTPS** — o script de verificação trata como aviso (transporte TLS OK), não como falha.
>
> **Certificado autoassinado:** o navegador exibe aviso até você confiar nele. Para homologação local sem aviso, gere com `mkcert localhost caixanamao.duckdns.org` e salve como `infra/nginx-tls/certs/server.crt` / `server.key`. Em produção real, prefira o TLS gerenciado do API Gateway/CloudFront ou um certificado válido (Let's Encrypt via DNS-01, já que o IP da instância é efêmero).

---

## 8. Desligamento e Economia de Custos

Para evitar consumo desnecessário de horas ou créditos de nuvem após a validação:
1. Derrube a stack de containers:
   ```bash
   bash scripts/deploy.sh --down
   ```
2. No Console AWS EC2, encerre a instância conforme a política do laboratório.

> [!WARNING]
> No **AWS Academy Sandbox** a instância é **destruída ao fim da sessão** (não fica parada esperando a próxima). Ao reabrir o laboratório, o provisionamento é feito de novo — instância, Security Group, Swap §4.3, deploy e atualização do IP no API Gateway (`bash scripts/configurar_api_gateway.sh --ec2-host <NOVO-IP>` — ver [`docs/api-gateway-aws.md`](./api-gateway-aws.md)).
>
> Para automação de **Auto Scaling Group** e observabilidade no **CloudWatch**, consulte [`docs/autoscaling-monitoramento-aws.md`](./autoscaling-monitoramento-aws.md).
