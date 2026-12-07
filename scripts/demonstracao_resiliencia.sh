#!/usr/bin/env bash
# =============================================================================
# Demonstração de resiliência — Issue #22
#
#   bash scripts/demonstracao_resiliencia.sh
#   bash scripts/demonstracao_resiliencia.sh --start
#   bash scripts/demonstracao_resiliencia.sh --dry-run
#
# Pré-requisito: stack de demonstração no ar
#   docker compose -f docker-compose.yml -f docker-compose.demo.yml up -d --build
#
# O script:
#   1. confere pedidos (:8000) e estoque (:8002) saudáveis;
#   2. usa /produtos/dev-tokens (habilitado pelo overlay demo);
#   3. executa um pedido de controle;
#   4. derruba SOMENTE o servico-estoque e exige falha controlada no pedido;
#   5. reinicia o estoque e repete até a recuperação (janela de 30s);
#   6. restaura o serviço mesmo em caso de erro (trap).
#
# Não use este roteiro em produção. Ele para um container de propósito.
# =============================================================================
set -euo pipefail

RAIZ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$RAIZ"

BASE="${PEDIDOS_URL:-http://127.0.0.1:8000}"
ESTOQUE_HEALTH="${ESTOQUE_URL:-http://127.0.0.1:8002}"
COMPOSE=(docker compose -f docker-compose.yml -f docker-compose.demo.yml)
START=0
DRY_RUN=0
STOPPED=0
WORK=""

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
if [ -z "$PYTHON_BIN" ]; then
    echo "ERRO: Python 3 funcional não encontrado (use PYTHON=...)." >&2
    exit 1
fi

case "${1:-}" in
    --start) START=1 ;;
    --dry-run) DRY_RUN=1 ;;
    -h|--help)
        sed -n '2,27p' "$0"
        exit 0
        ;;
    "") ;;
    *)
        echo "ERRO: parâmetro desconhecido: $1" >&2
        echo "Uso: bash scripts/demonstracao_resiliencia.sh [--start|--dry-run]" >&2
        exit 1
        ;;
esac

cleanup() {
    if [ "$STOPPED" -eq 1 ]; then
        echo "==> restaurando servico-estoque (trap)"
        "${COMPOSE[@]}" start servico-estoque >/dev/null 2>&1 || true
    fi
    if [ -n "$WORK" ]; then
        rm -rf "$WORK"
    fi
}
trap cleanup EXIT

wait_http() {
    local url="$1"
    local tentativas="${2:-40}"
    local rotulo="$3"
    for _ in $(seq 1 "$tentativas"); do
        if curl -fsS "$url" >/dev/null 2>&1; then
            echo "[OK] $rotulo"
            return 0
        fi
        sleep 2
    done
    echo "[FALHA] $rotulo não respondeu em $url" >&2
    return 1
}

nova_chave() {
    "$PYTHON_BIN" -c 'import uuid; print(uuid.uuid4())'
}

post_pedido() {
    local chave="$1"
    local resp
    if ! resp="$(curl -sS -X POST "$BASE/pedidos" \
        -H "Authorization: Bearer $TOKEN" \
        -H "Content-Type: application/json" \
        -H "Idempotency-Key: $chave" \
        -H "X-Correlation-ID: $(nova_chave)" \
        -d '{"itens":[{"item_id":"11111111-1111-1111-1111-111111111111","quantidade":1,"preco_unitario":"5.50"}]}' \
        -w $'\n%{http_code}')"; then
        echo "[FALHA] requisição HTTP não chegou ao servico-pedidos" >&2
        return 1
    fi
    HTTP_BODY="${resp%$'\n'*}"
    HTTP_CODE="${resp##*$'\n'}"
    echo "    POST /pedidos -> HTTP $HTTP_CODE"
    echo "    ${HTTP_BODY:0:240}"
}

echo "=========================================================="
echo "  CaixaNaMão — Demonstração de Resiliência (Issue #22)"
echo "=========================================================="
echo "Base: $BASE | estoque: $ESTOQUE_HEALTH"

if [ "$DRY_RUN" -eq 1 ]; then
    echo "[dry-run] não vai iniciar, parar ou reiniciar containers."
    echo "[dry-run] confira a stack com: ${COMPOSE[*]} ps"
    exit 0
fi

if [ "$START" -eq 1 ]; then
    echo "==> subindo a stack de demonstração"
    "${COMPOSE[@]}" up -d --build
fi

echo "==> verificando saúde inicial"
wait_http "$BASE/health" 40 "servico-pedidos /health"
wait_http "$ESTOQUE_HEALTH/health" 40 "servico-estoque /health"

echo "==> restaurando o estoque de demonstração"
curl -fsS -X POST "$BASE/produtos/reestocar" >/dev/null
echo "[OK] reestoque de demonstração executado"

echo "==> obtendo token de demonstração"
TOKENS="$(curl -fsS "$BASE/produtos/dev-tokens")"
TOKEN="$(printf '%s' "$TOKENS" | "$PYTHON_BIN" -c 'import json,sys; print(json.load(sys.stdin)["vendedor_a"])')"
if [ -z "$TOKEN" ]; then
    echo "ERRO: /produtos/dev-tokens não retornou vendedor_a; use o overlay docker-compose.demo.yml" >&2
    exit 1
fi
echo "[OK] token de demonstração obtido (não será exibido)"

echo "==> pedido de controle (estoque saudável)"
post_pedido "$(nova_chave)"
if [ "$HTTP_CODE" != "201" ]; then
    echo "ERRO: pedido de controle retornou $HTTP_CODE; o estoque pode estar sem saldo." >&2
    exit 1
fi
echo "[OK] pedido de controle confirmado"

echo "==> derrubando o servico-estoque"
"${COMPOSE[@]}" stop servico-estoque
STOPPED=1
sleep 2

echo "==> pedido durante a indisponibilidade (deve falhar de forma controlada)"
post_pedido "$(nova_chave)"
if [ "$HTTP_CODE" = "201" ]; then
    echo "ERRO: o pedido foi aceito com o estoque parado; a demonstração perdeu o efeito." >&2
    exit 1
fi
echo "[OK] falha controlada (HTTP $HTTP_CODE), sem confirmação de venda"

echo "==> reiniciando o servico-estoque"
"${COMPOSE[@]}" start servico-estoque
STOPPED=0
wait_http "$ESTOQUE_HEALTH/health" 40 "servico-estoque recuperado"

echo "==> aguardando o Circuit Breaker liberar novas chamadas"
recuperou=0
for _ in $(seq 1 10); do
    post_pedido "$(nova_chave)"
    if [ "$HTTP_CODE" = "201" ]; then
        recuperou=1
        break
    fi
    sleep 3
done
if [ "$recuperou" -ne 1 ]; then
    echo "ERRO: o pedido não voltou a ser aceito após a recuperação do estoque." >&2
    exit 1
fi
echo "[OK] recuperação confirmada: o fluxo voltou a confirmar pedidos"

echo
echo "=== DEMONSTRAÇÃO DE RESILIÊNCIA CONCLUÍDA ==="
echo "Evidência adicional: ${COMPOSE[*]} logs --tail=40 servico-pedidos | grep -i \"circuit\\|estoque\""
