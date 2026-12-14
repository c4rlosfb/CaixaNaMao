#!/usr/bin/env bash
# =============================================================================
# Demonstração completa da Sprint 6 — Réplicas, Balanceamento, Failover,
# Fluxo Assíncrono (202 Accepted + SSE) e Consumo de Memória na t3.micro
# (Issue #93).
#
#   bash scripts/demo_sprint6.sh
#   bash scripts/demo_sprint6.sh --url https://caixanamao.duckdns.org:8443
#   bash scripts/demo_sprint6.sh --dry-run
#   bash scripts/demo_sprint6.sh --skip-failover
#
# Pré-requisito: stack rodando com o overlay de réplicas (em dev local use --profile localstack):
#   docker compose -f docker-compose.yml -f docker-compose.tls.yml \
#                  -f docker-compose.replicas.yml -f docker-compose.demo.yml \
#                  --profile localstack up -d --build
#   curl -kfsS -X POST https://localhost:8443/produtos/reestocar
#
# O overlay demo é necessário para o reestoque dos itens de exemplo; sem ele,
# ajuste ITEM_ID para um item já existente no catálogo.
#
# O script demonstra em um comando:
#   1. Alternância do header `X-Instance-ID` entre réplicas em `/health`;
#   2. Fluxo assíncrono `POST /pedidos/async` (202 Accepted) + acompanhamento
#      em tempo real via SSE (`GET /pedidos/{id}/eventos`);
#   3. Failover real derrubando 1 réplica de `servico-pedidos` e comprovando
#      continuidade do serviço (restaurando a réplica via `trap` mesmo em erro);
#   4. Consumo de memória real com `docker stats --no-stream`.
# =============================================================================
set -euo pipefail

RAIZ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$RAIZ"

BASE_URL="${BASE_URL:-https://localhost:8443}"
LOGIN_USER="${LOGIN_USER:-barraca01}"
LOGIN_PASS="${LOGIN_PASS:-barraca-demo-123}"
ITEM_ID="${ITEM_ID:-11111111-1111-1111-1111-111111111111}"
ITEM_PRECO="${ITEM_PRECO:-5.50}"
DRY_RUN=0
SKIP_FAILOVER=0
REPLICA_PARADA=""

usage() {
    sed -n '2,23p' "$0"
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --url)
            if [ "$#" -lt 2 ] || [ -z "${2:-}" ]; then
                echo "ERRO: --url requer uma URL." >&2
                exit 1
            fi
            BASE_URL="${2%/}"
            shift 2
            ;;
        --dry-run)
            DRY_RUN=1
            shift
            ;;
        --skip-failover)
            SKIP_FAILOVER=1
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

cleanup() {
    if [ -n "$REPLICA_PARADA" ]; then
        echo "==> restaurando réplica parada (${REPLICA_PARADA}) via trap..."
        docker start "$REPLICA_PARADA" >/dev/null 2>&1 || true
        REPLICA_PARADA=""
    fi
}
trap cleanup EXIT

PYTHON_BIN="${PYTHON:-}"
if [ -z "$PYTHON_BIN" ]; then
    for candidato in python3 python; do
        if command -v "$candidato" >/dev/null 2>&1 &&
            "$candidato" -c 'import sys; raise SystemExit(0 if sys.version_info.major == 3 else 1)' >/dev/null 2>&1; then
            PYTHON_BIN="$candidato"
            break
        fi
    done
fi

novo_uuid() {
    if [ -n "$PYTHON_BIN" ]; then
        "$PYTHON_BIN" -c 'import uuid; print(uuid.uuid4())'
    elif command -v uuidgen >/dev/null 2>&1; then
        uuidgen | tr '[:upper:]' '[:lower:]'
    else
        cat /proc/sys/kernel/random/uuid
    fi
}

echo "================================================================="
echo "  CaixaNaMão — Demonstração Sprint 6 (Réplicas, Async/SSE, RAM)"
echo "================================================================="
echo "Alvo: ${BASE_URL}"

if [ "$DRY_RUN" -eq 1 ]; then
    echo "[dry-run] Etapas planejadas (sem alterar containers):"
    echo "  1. 8 requisições GET ${BASE_URL}/health verificando alternância de X-Instance-ID"
    echo "  2. Login (${LOGIN_USER}) -> POST ${BASE_URL}/pedidos/async (202 Accepted) -> SSE /pedidos/{id}/eventos"
    echo "  3. Failover: docker stop <replica-1> -> GET /health (200) -> docker start <replica-1>"
    echo "  4. Memória: docker stats --no-stream"
    exit 0
fi

# -----------------------------------------------------------------------------
# 1. Alternância de X-Instance-ID entre réplicas
# -----------------------------------------------------------------------------
echo
echo "==> [1/4] Testando balanceamento dinâmico em GET ${BASE_URL}/health (8 chamadas)"
INSTANCIAS_VISTAS=""
for i in $(seq 1 8); do
    HDR="$(curl -skD - -o /dev/null "${BASE_URL}/health" || true)"
    STATUS="$(printf '%s\n' "$HDR" | awk 'NR==1 {print $2}')"
    IID="$(printf '%s\n' "$HDR" | grep -i '^x-instance-id:' | head -1 | awk '{print $2}' | tr -d '\r')"
    IID="${IID:-<sem-header>}"
    echo "    #${i}: HTTP ${STATUS:-ERR} | X-Instance-ID=${IID}"
    if [ "$IID" != "<sem-header>" ] && ! printf '%s\n' "$INSTANCIAS_VISTAS" | grep -qxF "$IID"; then
        INSTANCIAS_VISTAS="${INSTANCIAS_VISTAS}${IID}"$'\n'
    fi
done
QTD_INSTANCIAS="$(printf '%s' "$INSTANCIAS_VISTAS" | grep -c . || true)"
echo "    Instâncias distintas observadas: ${QTD_INSTANCIAS}"

# -----------------------------------------------------------------------------
# 2. Fluxo Assíncrono (POST /pedidos/async -> 202 Accepted + SSE)
# -----------------------------------------------------------------------------
echo
echo "==> [2/4] Testando fluxo assíncrono (202 Accepted + SSE)"
LOGIN_RESP="$(curl -sk -X POST "${BASE_URL}/auth/login" \
    -H "Content-Type: application/json" \
    -d "{\"login\":\"${LOGIN_USER}\",\"senha\":\"${LOGIN_PASS}\"}" || true)"

TOKEN=""
if [ -n "$PYTHON_BIN" ] && [ -n "$LOGIN_RESP" ]; then
    TOKEN="$(printf '%s' "$LOGIN_RESP" | "$PYTHON_BIN" -c 'import json,sys; d=json.load(sys.stdin); print(d.get("access_token",""))' 2>/dev/null || true)"
fi

if [ -z "$TOKEN" ]; then
    echo "    [AVISO] Não foi possível autenticar com LOGIN_USER=${LOGIN_USER}; defina LOGIN_USER/LOGIN_PASS para testar /pedidos/async."
else
    CHAVE="$(novo_uuid)"
    CID="$(novo_uuid)"
    ASYNC_RAW="$(curl -sk -X POST "${BASE_URL}/pedidos/async" \
        -H "Authorization: Bearer ${TOKEN}" \
        -H "Content-Type: application/json" \
        -H "Idempotency-Key: ${CHAVE}" \
        -H "X-Correlation-ID: ${CID}" \
        -d "{\"itens\":[{\"item_id\":\"${ITEM_ID}\",\"quantidade\":1,\"preco_unitario\":\"${ITEM_PRECO}\"}]}" \
        -w $'\n%{http_code}' || true)"
    ASYNC_BODY="${ASYNC_RAW%$'\n'*}"
    ASYNC_CODE="${ASYNC_RAW##*$'\n'}"
    echo "    POST /pedidos/async -> HTTP ${ASYNC_CODE}"
    echo "    ${ASYNC_BODY:0:240}"

    if [ "$ASYNC_CODE" = "202" ] && [ -n "$PYTHON_BIN" ]; then
        PEDIDO_ID="$(printf '%s' "$ASYNC_BODY" | "$PYTHON_BIN" -c 'import json,sys; d=json.load(sys.stdin); print(d.get("pedido_id") or d.get("id") or "")' 2>/dev/null || true)"
        if [ -n "$PEDIDO_ID" ]; then
            echo "    Acompanhando SSE em GET ${BASE_URL}/pedidos/${PEDIDO_ID}/eventos (timeout 15s)..."
            curl -skN --max-time 15 \
                -H "Authorization: Bearer ${TOKEN}" \
                -H "Accept: text/event-stream" \
                "${BASE_URL}/pedidos/${PEDIDO_ID}/eventos" | head -n 10 || true
        fi
    else
        echo "    [INFO] Endpoint /pedidos/async ainda não retornou 202 (aguardando merge da Issue #95 ou ajuste de credencial/estoque)."
    fi
fi

# -----------------------------------------------------------------------------
# 3. Failover derrubando 1 réplica de servico-pedidos
# -----------------------------------------------------------------------------
echo
echo "==> [3/4] Failover de réplica (servico-pedidos)"
if [ "$SKIP_FAILOVER" -eq 1 ]; then
    echo "    [ignorado via --skip-failover]"
else
    REPLICAS_PEDIDOS="$(docker ps --filter 'label=com.docker.compose.service=servico-pedidos' --format '{{.Names}}' | sort || true)"
    TOTAL_PEDIDOS="$(printf '%s\n' "$REPLICAS_PEDIDOS" | grep -c . || true)"
    if [ "$TOTAL_PEDIDOS" -lt 2 ]; then
        echo "    [AVISO] Apenas ${TOTAL_PEDIDOS} réplica(s) de servico-pedidos ativa(s); failover exige >= 2 réplicas."
    else
        ALVO="$(printf '%s\n' "$REPLICAS_PEDIDOS" | head -1)"
        echo "    Derrubando réplica: ${ALVO} (total ativo antes: ${TOTAL_PEDIDOS})"
        docker stop "$ALVO" >/dev/null
        REPLICA_PARADA="$ALVO"
        sleep 2

        OK_COUNT=0
        for i in $(seq 1 4); do
            CODE="$(curl -sk -o /dev/null -w '%{http_code}' "${BASE_URL}/health" || true)"
            echo "    Failover check #${i}: HTTP ${CODE}"
            [ "$CODE" = "200" ] && OK_COUNT=$((OK_COUNT + 1))
        done
        if [ "$OK_COUNT" -eq 0 ]; then
            echo "    [FALHA] Nenhuma requisição respondeu 200 após derrubar ${ALVO}." >&2
            exit 1
        fi
        echo "    [OK] Continuidade confirmada (${OK_COUNT}/4 HTTP 200 com ${ALVO} parada)."

        echo "    Restaurando réplica: ${ALVO}"
        docker start "$ALVO" >/dev/null
        REPLICA_PARADA=""
    fi
fi

# -----------------------------------------------------------------------------
# 4. Consumo de memória real na EC2 t3.micro
# -----------------------------------------------------------------------------
echo
echo "==> [4/4] Consumo de memória (docker stats --no-stream)"
if command -v docker >/dev/null 2>&1; then
    docker stats --no-stream --format 'table {{.Name}}\t{{.CPUPerc}}\t{{.MemUsage}}\t{{.MemPerc}}'
fi

echo
echo "=== DEMONSTRAÇÃO SPRINT 6 CONCLUÍDA ==="
