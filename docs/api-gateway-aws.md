# AWS API Gateway (HTTP API HTTPS, CORS e Roteamento para PWA)

> **Projeto:** CaixaNaMão  
> **Sprint:** 4 — Issue #15 (`[Issue 14] Configurar AWS API Gateway`)  
> **ADRs relacionados:** ADR-002 (REST), ADR-006 (UUID), ADR-008 (Multi-Tenancy/RBAC), ADR-010 (Deploy PWA HTTPS)

---

## 1. Papel Arquitetural no AWS Academy Sandbox

No ambiente **AWS Academy Learner Lab**, a instância EC2 `t3.micro` recebe um **IP público HTTP efêmero** a cada nova sessão. Como navegadores modernos bloqueiam o registro de **Service Workers** e chamadas HTTP a partir de páginas HTTPS (*Mixed Content*), o **AWS API Gateway (HTTP API v2)** atua como borda única HTTPS gerenciada:

```text
PWA (HTTPS) ──► AWS API Gateway (https://<api-id>.execute-api.us-east-1.amazonaws.com)
                    ├── /auth, /auth/*               ──► http://<EC2_HOST>:8001 (servico-autenticacao)
                    └── /pedidos*, /produtos*,
                        /estoque/cotas/*, /admin/*,
                        /health                      ──► http://<EC2_HOST>:8000 (servico-pedidos)
```

---

## 2. Como Provisionar e Atualizar o IP Efêmero

Toda a configuração é automatizada via [`scripts/configurar_api_gateway.sh`](../scripts/configurar_api_gateway.sh) usando `aws apigatewayv2` (compatível com a `LabRole` do AWS Academy), mantendo a especificação declarativa em [`infra/aws/api-gateway-routes.json`](../infra/aws/api-gateway-routes.json).

### 2.1 Primeira criação (ou atualização após trocar o IP da EC2)

```bash
bash scripts/configurar_api_gateway.sh \
  --ec2-host <IP_PUBLICO_OU_DUCKDNS_DA_EC2> \
  --pwa-origin https://<SUA-ORIGEM-PWA>
```

Ao rodar novamente com um novo `--ec2-host`, o script **reutiliza o mesmo `ApiId`** (preservando a URL `https://<api-id>.execute-api.us-east-1.amazonaws.com`) e atualiza apenas o `IntegrationUri` das duas integrações (`:8001` e `:8000`).

### 2.2 Simulação sem chamar a AWS (`--dry-run`)

```bash
bash scripts/configurar_api_gateway.sh \
  --ec2-host 54.160.220.71 \
  --pwa-origin https://caixanamao.github.io \
  --dry-run
```

### 2.3 Remoção da API (`--delete`)

```bash
bash scripts/configurar_api_gateway.sh --delete
```

---

## 3. Segurança, CORS e Throttling

- **CORS explícito:** permite `GET, POST, PATCH, PUT, DELETE, OPTIONS` para as origens informadas em `--pwa-origin` (além de `http://localhost:8080` e `http://localhost:8000`), liberando os headers `Authorization`, `Content-Type`, `X-Correlation-ID`, `X-Request-ID`, `Idempotency-Key` e `X-Terminal-ID`, e expondo `X-Correlation-ID` e `X-Request-ID`.
- **Throttling / Rate Limiting:** stage `$default` configurado por padrão com **20 req/s** (`ThrottlingRateLimit=20`) e rajada de **40** (`ThrottlingBurstLimit=40`), protegendo a instância `t3.micro` contra sobrecarga.
- **Security Group na EC2:** para que o API Gateway alcance os dois serviços REST, libere apenas `22` (SSH), `8000` (`servico-pedidos`) e `8001` (`servico-autenticacao`). **PostgreSQL (`5432`/`5433`), Redis (`6379`) e gRPC (`50051`) permanecem estritamente em `127.0.0.1` via `docker-compose.homolog.yml`.**

---

## 4. Checklist de Validação Pós-Provisionamento

```bash
API_URL="https://<API_ID>.execute-api.us-east-1.amazonaws.com"
CORR_ID="$(python3 -c 'import uuid; print(uuid.uuid4())')"

# 1. Health check com certificado TLS válido + preservação do X-Correlation-ID
curl -i -H "X-Correlation-ID: ${CORR_ID}" "${API_URL}/health"

# 2. Preflight CORS (OPTIONS) simulando o PWA em HTTPS
curl -i -X OPTIONS "${API_URL}/pedidos/sincronizar-offline" \
  -H "Origin: https://<SUA-ORIGEM-PWA>" \
  -H "Access-Control-Request-Method: POST" \
  -H "Access-Control-Request-Headers: Authorization,Content-Type,X-Correlation-ID,Idempotency-Key,X-Terminal-ID"
```
