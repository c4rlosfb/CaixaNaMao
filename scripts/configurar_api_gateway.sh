#!/usr/bin/env bash
# =============================================================================
# Provisiona ou atualiza o AWS API Gateway (HTTP API v2) como borda HTTPS
# para o CaixaNaMão na EC2 do AWS Academy Sandbox (Issue #15 / ADR-010).
#
# Uso:
#   bash scripts/configurar_api_gateway.sh --ec2-host 54.x.x.x --pwa-origin https://usuario.github.io
#   bash scripts/configurar_api_gateway.sh --ec2-host caixanamao.duckdns.org --dry-run
#   bash scripts/configurar_api_gateway.sh --delete
# =============================================================================
set -euo pipefail

API_NAME="${API_NAME:-caixanamao-http-api}"
REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-us-east-1}}"
EC2_HOST=""
PWA_ORIGINS=("http://localhost:8080" "http://localhost:8000")
RATE_LIMIT="20"
BURST_LIMIT="40"
DRY_RUN="false"
DELETE_API="false"

usage() {
    cat <<'EOF'
Uso: bash scripts/configurar_api_gateway.sh [opções]

Opções:
  --ec2-host <IP_OU_HOST>   IP público ou domínio da EC2 (obrigatório para criar/atualizar)
  --pwa-origin <URL>        Origem HTTPS do PWA para CORS (pode repetir ou separar por vírgula)
  --region <REGION>         Região AWS (padrão: us-east-1)
  --api-name <NOME>         Nome da HTTP API (padrão: caixanamao-http-api)
  --rate-limit <RPS>        Throttling rate limit req/s no stage $default (padrão: 20)
  --burst-limit <BURST>     Throttling burst limit no stage $default (padrão: 40)
  --dry-run                 Simula e imprime os comandos sem chamar a AWS
  --delete                  Remove a HTTP API pelo nome
  -h, --help                Exibe esta ajuda
EOF
}

exigir_valor() {
    if [ "$#" -lt 2 ] || [ -z "${2:-}" ]; then
        echo "ERRO: a opção $1 requer um valor." >&2
        usage >&2
        exit 1
    fi
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --ec2-host)
            exigir_valor "$@"
            EC2_HOST="$2"
            shift 2
            ;;
        --pwa-origin)
            exigir_valor "$@"
            IFS=',' read -r -a extras <<< "$2"
            for origem in "${extras[@]}"; do
                [ -n "$origem" ] && PWA_ORIGINS+=("$origem")
            done
            shift 2
            ;;
        --region)
            exigir_valor "$@"
            REGION="$2"
            shift 2
            ;;
        --api-name)
            exigir_valor "$@"
            API_NAME="$2"
            shift 2
            ;;
        --rate-limit)
            exigir_valor "$@"
            RATE_LIMIT="$2"
            shift 2
            ;;
        --burst-limit)
            exigir_valor "$@"
            BURST_LIMIT="$2"
            shift 2
            ;;
        --dry-run)
            DRY_RUN="true"
            shift
            ;;
        --delete)
            DELETE_API="true"
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "ERRO: parâmetro desconhecido: $1" >&2
            usage >&2
            exit 1
            ;;
    esac
done

if [ "$DELETE_API" != "true" ] && [ -z "$EC2_HOST" ]; then
    echo "ERRO: informe --ec2-host <IP_OU_HOST> (ou use --delete)." >&2
    exit 1
fi

# Deduplicar origens de CORS preservando ordem
CORS_ORIGINS_JSON="["
SEEN_ORIGINS=""
FIRST_ORIGIN="true"
for origem in "${PWA_ORIGINS[@]}"; do
    limpa="${origem%/}"
    if printf '%s\n' "$SEEN_ORIGINS" | grep -qxF "$limpa"; then
        continue
    fi
    SEEN_ORIGINS="${SEEN_ORIGINS}"$'\n'"${limpa}"
    if [ "$FIRST_ORIGIN" = "true" ]; then
        FIRST_ORIGIN="false"
    else
        CORS_ORIGINS_JSON="${CORS_ORIGINS_JSON},"
    fi
    CORS_ORIGINS_JSON="${CORS_ORIGINS_JSON}\"${limpa}\""
done
CORS_ORIGINS_JSON="${CORS_ORIGINS_JSON}]"

CORS_CONFIG_JSON=$(cat <<EOF
{"AllowOrigins":${CORS_ORIGINS_JSON},"AllowMethods":["GET","POST","PATCH","PUT","DELETE","OPTIONS"],"AllowHeaders":["Authorization","Content-Type","X-Correlation-ID","X-Request-ID","Idempotency-Key","X-Terminal-ID"],"ExposeHeaders":["X-Correlation-ID","X-Request-ID"],"MaxAge":3600}
EOF
)

AUTH_URI="http://${EC2_HOST}:8001"
PEDIDOS_URI="http://${EC2_HOST}:8000"
INTEGRATION_REQUEST_PARAMS='{"overwrite:path":"$request.path"}'

ROTAS_AUTH=(
    "ANY /auth"
    "ANY /auth/{proxy+}"
    "GET /audit/acoes"
)

ROTAS_PEDIDOS=(
    "ANY /pedidos"
    "ANY /pedidos/{proxy+}"
    "ANY /produtos"
    "ANY /produtos/{proxy+}"
    "ANY /estoque/cotas/{proxy+}"
    "ANY /admin/{proxy+}"
    "GET /health"
)

if [ "$DRY_RUN" = "true" ]; then
    echo "==================== [DRY-RUN] AWS API Gateway (HTTP API v2) ===================="
    echo "Região        : ${REGION}"
    echo "API Name      : ${API_NAME}"
    echo "EC2 Host      : ${EC2_HOST:-<delete>}"
    echo "Auth URI      : ${AUTH_URI}"
    echo "Pedidos URI   : ${PEDIDOS_URI}"
    echo "Throttling    : rate=${RATE_LIMIT}/s burst=${BURST_LIMIT}"
    echo "CORS JSON     : ${CORS_CONFIG_JSON}"
    echo "Rotas Auth    : ${ROTAS_AUTH[*]}"
    echo "Rotas Pedidos : ${ROTAS_PEDIDOS[*]}"
    if [ "$DELETE_API" = "true" ]; then
        echo "Comando       : aws apigatewayv2 delete-api --region ${REGION} --api-id <API_ID>"
    else
        echo "Req Params    : ${INTEGRATION_REQUEST_PARAMS}"
        echo "Comandos      : create-api / update-api + 2 integrations (HTTP_PROXY 1.0, overwrite:path) + 10 routes + delete-route (obsoletas) + stage \$default"
    fi
    echo "=================================================================================="
    exit 0
fi

if ! command -v aws >/dev/null 2>&1; then
    echo "ERRO: AWS CLI v2 ('aws') não encontrado no PATH." >&2
    exit 1
fi

buscar_api_id() {
    aws apigatewayv2 get-apis --region "$REGION" \
        --query "Items[?Name=='${API_NAME}'].ApiId | [0]" \
        --output text 2>/dev/null || true
}

API_ID="$(buscar_api_id)"
[ "$API_ID" = "None" ] && API_ID=""

if [ "$DELETE_API" = "true" ]; then
    if [ -z "$API_ID" ]; then
        echo "==> Nenhuma HTTP API encontrada com nome '${API_NAME}' na região ${REGION}."
        exit 0
    fi
    aws apigatewayv2 delete-api --region "$REGION" --api-id "$API_ID"
    echo "==> HTTP API '${API_NAME}' (${API_ID}) removida."
    exit 0
fi

if [ -z "$API_ID" ]; then
    echo "==> Criando HTTP API '${API_NAME}' na região ${REGION}..."
    API_ID="$(aws apigatewayv2 create-api \
        --region "$REGION" \
        --name "$API_NAME" \
        --protocol-type HTTP \
        --cors-configuration "$CORS_CONFIG_JSON" \
        --query 'ApiId' --output text)"
else
    echo "==> Atualizando HTTP API existente '${API_NAME}' (${API_ID})..."
    aws apigatewayv2 update-api \
        --region "$REGION" \
        --api-id "$API_ID" \
        --cors-configuration "$CORS_CONFIG_JSON" >/dev/null
fi

garantir_integracao() {
    local target_uri="$1"
    local porta_pattern="$2"
    local integracao_id

    integracao_id="$(aws apigatewayv2 get-integrations \
        --region "$REGION" \
        --api-id "$API_ID" \
        --query "Items[?contains(IntegrationUri, '${porta_pattern}')].IntegrationId | [0]" \
        --output text 2>/dev/null || true)"
    [ "$integracao_id" = "None" ] && integracao_id=""

    if [ -z "$integracao_id" ]; then
        integracao_id="$(aws apigatewayv2 create-integration \
            --region "$REGION" \
            --api-id "$API_ID" \
            --integration-type HTTP_PROXY \
            --integration-method ANY \
            --integration-uri "$target_uri" \
            --request-parameters "$INTEGRATION_REQUEST_PARAMS" \
            --payload-format-version 1.0 \
            --timeout-in-millis 15000 \
            --query 'IntegrationId' --output text)"
    else
        aws apigatewayv2 update-integration \
            --region "$REGION" \
            --api-id "$API_ID" \
            --integration-id "$integracao_id" \
            --integration-uri "$target_uri" \
            --request-parameters "$INTEGRATION_REQUEST_PARAMS" >/dev/null
    fi
    printf '%s\n' "$integracao_id"
}

echo "==> Configurando integrações HTTP_PROXY (:8001 auth e :8000 pedidos)..."
AUTH_INT_ID="$(garantir_integracao "$AUTH_URI" ":8001")"
PEDIDOS_INT_ID="$(garantir_integracao "$PEDIDOS_URI" ":8000")"

garantir_rota() {
    local route_key="$1"
    local integracao_id="$2"
    local route_id

    route_id="$(aws apigatewayv2 get-routes \
        --region "$REGION" \
        --api-id "$API_ID" \
        --query "Items[?RouteKey=='${route_key}'].RouteId | [0]" \
        --output text 2>/dev/null || true)"
    [ "$route_id" = "None" ] && route_id=""

    if [ -z "$route_id" ]; then
        aws apigatewayv2 create-route \
            --region "$REGION" \
            --api-id "$API_ID" \
            --route-key "$route_key" \
            --target "integrations/${integracao_id}" >/dev/null
    else
        aws apigatewayv2 update-route \
            --region "$REGION" \
            --api-id "$API_ID" \
            --route-id "$route_id" \
            --target "integrations/${integracao_id}" >/dev/null
    fi
}

echo "==> Garantindo rotas do servico-autenticacao e servico-pedidos..."
for rota in "${ROTAS_AUTH[@]}"; do
    garantir_rota "$rota" "$AUTH_INT_ID"
done
for rota in "${ROTAS_PEDIDOS[@]}"; do
    garantir_rota "$rota" "$PEDIDOS_INT_ID"
done

# Remove rotas obsoletas (ex.: ANY /audit ou ANY /audit/{proxy+} de versões anteriores)
# para garantir menor privilégio na borda sem expor POST /audit/events.
ROTAS_DESEJADAS=("${ROTAS_AUTH[@]}" "${ROTAS_PEDIDOS[@]}")

rota_eh_desejada() {
    local candidata="$1"
    local r
    for r in "${ROTAS_DESEJADAS[@]}"; do
        if [ "$r" = "$candidata" ]; then
            return 0
        fi
    done
    return 1
}

echo "==> Verificando e removendo rotas obsoletas na HTTP API..."
ROTAS_EXISTENTES="$(aws apigatewayv2 get-routes \
    --region "$REGION" \
    --api-id "$API_ID" \
    --query 'Items[].[RouteId,RouteKey]' \
    --output text 2>/dev/null || true)"

while IFS=$'\t' read -r existing_id existing_key; do
    [ -z "$existing_id" ] && continue
    [ "$existing_id" = "None" ] && continue
    if ! rota_eh_desejada "$existing_key"; then
        echo "    removendo rota obsoleta: ${existing_key} (${existing_id})"
        aws apigatewayv2 delete-route \
            --region "$REGION" \
            --api-id "$API_ID" \
            --route-id "$existing_id" >/dev/null
    fi
done <<< "$ROTAS_EXISTENTES"

STAGE_EXISTS="$(aws apigatewayv2 get-stages \
    --region "$REGION" \
    --api-id "$API_ID" \
    --query "Items[?StageName=='\$default'].StageName | [0]" \
    --output text 2>/dev/null || true)"
[ "$STAGE_EXISTS" = "None" ] && STAGE_EXISTS=""

STAGE_SETTINGS="{\"ThrottlingRateLimit\":${RATE_LIMIT},\"ThrottlingBurstLimit\":${BURST_LIMIT}}"

if [ -z "$STAGE_EXISTS" ]; then
    aws apigatewayv2 create-stage \
        --region "$REGION" \
        --api-id "$API_ID" \
        --stage-name '$default' \
        --auto-deploy \
        --default-route-settings "$STAGE_SETTINGS" >/dev/null
else
    aws apigatewayv2 update-stage \
        --region "$REGION" \
        --api-id "$API_ID" \
        --stage-name '$default' \
        --auto-deploy \
        --default-route-settings "$STAGE_SETTINGS" >/dev/null
fi

ENDPOINT="https://${API_ID}.execute-api.${REGION}.amazonaws.com"
echo
echo "==================== AWS API Gateway Configurado ===================="
echo "API ID       : ${API_ID}"
echo "Endpoint URL : ${ENDPOINT}"
echo "Auth Target  : ${AUTH_URI}"
echo "Pedidos      : ${PEDIDOS_URI}"
echo
echo "Testes de validação:"
echo "  curl -i ${ENDPOINT}/health"
echo "  curl -i -X OPTIONS ${ENDPOINT}/pedidos/sincronizar-offline -H 'Origin: ${PWA_ORIGINS[0]}' -H 'Access-Control-Request-Method: POST' -H 'Access-Control-Request-Headers: Authorization,X-Correlation-ID,Idempotency-Key,X-Terminal-ID'"
echo "====================================================================="
