#!/usr/bin/env bash
# =============================================================================
# Teste de regressão automatizado (Issue #64 / PR #68):
#   1. --dry-run faz 0 chamadas ao AWS CLI;
#   2. Limpeza de rotas obsoletas (ANY /audit, ANY /audit/{proxy+},
#      ANY /auth/oauth/{proxy+}) em HTTP API pré-existente via fake aws stateful;
#   3. Todas as 10 rotas desejadas permanecem intactas (incluindo GET /audit/acoes);
#   4. 2ª execução é 100% idempotente (0 create-route, 0 delete-route);
#   5. Allowlist OAUTH_ALLOWED_REDIRECT_URIS em .env.example e docker-compose.yml
#      contém as origens 8443, 8080 e 8081 (localhost e 127.0.0.1).
#
# Uso: bash scripts/test_api_gateway_rotas.sh
# =============================================================================
set -euo pipefail

RAIZ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$RAIZ"

TMPDIR_TEST="$(mktemp -d)"
trap 'rm -rf "$TMPDIR_TEST"' EXIT

ROUTES_FILE="$TMPDIR_TEST/routes.tsv"
LOG_FILE="$TMPDIR_TEST/aws_calls.log"

cat > "$TMPDIR_TEST/aws" <<'EOF'
#!/usr/bin/env bash
set -euo pipefail
cmd="${2:-}"
echo "$*" >> "$LOG_FILE"
case "$cmd" in
  get-apis)
    echo "api-test-123"
    ;;
  update-api|update-integration|update-route|create-stage|update-stage)
    :
    ;;
  get-integrations)
    if [[ "$*" == *":8001"* ]]; then
      echo "int-auth-8001"
    else
      echo "int-pedidos-8000"
    fi
    ;;
  get-routes)
    if [[ "$*" == *"Items[].[RouteId,RouteKey]"* ]]; then
      cat "$ROUTES_FILE"
    else
      rk="$(printf '%s' "$*" | sed -n "s/.*RouteKey=='\([^']*\)'.*/\1/p")"
      awk -F'\t' -v rk="$rk" '$2==rk {print $1; exit}' "$ROUTES_FILE"
    fi
    ;;
  create-route)
    rk=""
    prev=""
    for arg in "$@"; do
      if [ "$prev" = "--route-key" ]; then
        rk="$arg"
        break
      fi
      prev="$arg"
    done
    new_id="rt-new-$(wc -l < "$ROUTES_FILE" | tr -d ' ')"
    printf "%s\t%s\n" "$new_id" "$rk" >> "$ROUTES_FILE"
    ;;
  delete-route)
    rid=""
    prev=""
    for arg in "$@"; do
      if [ "$prev" = "--route-id" ]; then
        rid="$arg"
        break
      fi
      prev="$arg"
    done
    grep -v "^${rid}	" "$ROUTES_FILE" > "${ROUTES_FILE}.tmp"
    mv "${ROUTES_FILE}.tmp" "$ROUTES_FILE"
    ;;
  get-stages)
    echo '$default'
    ;;
  *)
    echo "ERRO: comando aws fake inesperado: $*" >&2
    exit 1
    ;;
esac
EOF
chmod +x "$TMPDIR_TEST/aws"

export PATH="$TMPDIR_TEST:$PATH"
export ROUTES_FILE LOG_FILE

assert_eq() {
    local esperado="$1"
    local atual="$2"
    local msg="$3"
    if [ "$esperado" != "$atual" ]; then
        echo "FALHA: ${msg} (esperado='${esperado}', atual='${atual}')" >&2
        exit 1
    fi
}

# --- Teste 1: --dry-run deve fazer 0 chamadas ao aws CLI ---
: > "$LOG_FILE"
: > "$ROUTES_FILE"
bash scripts/configurar_api_gateway.sh --ec2-host caixanamao.duckdns.org --dry-run >/dev/null
CHAMADAS_DRY="$(wc -l < "$LOG_FILE" | tr -d ' ')"
assert_eq "0" "$CHAMADAS_DRY" "--dry-run nao deve chamar o aws CLI"
echo "[OK] Teste 1: --dry-run realizou 0 chamadas ao aws CLI"

# --- Teste 2: Limpeza de rotas obsoletas em API já existente ---
printf "rt-old-1\tANY /audit\nrt-old-2\tANY /audit/{proxy+}\nrt-old-3\tANY /auth/oauth/{proxy+}\nrt-keep-1\tGET /health\n" > "$ROUTES_FILE"
: > "$LOG_FILE"

bash scripts/configurar_api_gateway.sh --ec2-host caixanamao.duckdns.org >/dev/null

DELETES_EXEC1="$(grep -c ' delete-route ' "$LOG_FILE" || true)"
assert_eq "3" "$DELETES_EXEC1" "1a execucao deve remover exatamente as 3 rotas obsoletas"

for obsoleta in "ANY /audit" "ANY /audit/{proxy+}" "ANY /auth/oauth/{proxy+}"; do
    if awk -F'\t' -v rk="$obsoleta" '$2==rk {found=1} END {exit !found}' "$ROUTES_FILE"; then
        echo "FALHA: rota obsoleta ainda presente apos cleanup: ${obsoleta}" >&2
        exit 1
    fi
done

ROTAS_ESPERADAS=(
    "ANY /auth"
    "ANY /auth/{proxy+}"
    "GET /audit/acoes"
    "ANY /pedidos"
    "ANY /pedidos/{proxy+}"
    "ANY /produtos"
    "ANY /produtos/{proxy+}"
    "ANY /estoque/cotas/{proxy+}"
    "ANY /admin/{proxy+}"
    "GET /health"
)
TOTAL_FINAIS="$(wc -l < "$ROUTES_FILE" | tr -d ' ')"
assert_eq "${#ROTAS_ESPERADAS[@]}" "$TOTAL_FINAIS" "total de rotas finais deve ser 10"

for desejada in "${ROTAS_ESPERADAS[@]}"; do
    if ! awk -F'\t' -v rk="$desejada" '$2==rk {found=1} END {exit !found}' "$ROUTES_FILE"; then
        echo "FALHA: rota desejada ausente apos execucao: ${desejada}" >&2
        exit 1
    fi
done
echo "[OK] Teste 2: 3 rotas obsoletas removidas e todas as 10 rotas desejadas preservadas"

# --- Teste 3: 2a execucao deve ser 100% idempotente (0 creates, 0 deletes) ---
: > "$LOG_FILE"
bash scripts/configurar_api_gateway.sh --ec2-host caixanamao.duckdns.org >/dev/null
CREATES_EXEC2="$(grep -c ' create-route ' "$LOG_FILE" || true)"
DELETES_EXEC2="$(grep -c ' delete-route ' "$LOG_FILE" || true)"
assert_eq "0" "$CREATES_EXEC2" "2a execucao nao deve recriar rotas"
assert_eq "0" "$DELETES_EXEC2" "2a execucao nao deve deletar rotas"
echo "[OK] Teste 3: 2a execucao idempotente (0 create-route, 0 delete-route)"

# --- Teste 4: Regressao da allowlist OAuth (8443, 8080 e 8081) ---
for arq in ".env.example" "docker-compose.yml"; do
    linha="$(grep 'OAUTH_ALLOWED_REDIRECT_URIS' "$arq" | head -1)"
    for uri in "https://localhost:8443/" "http://localhost:8080/" "http://localhost:8081/" "http://127.0.0.1:8081/"; do
        if [[ "$linha" != *"$uri"* ]]; then
            echo "FALHA: ${uri} ausente em OAUTH_ALLOWED_REDIRECT_URIS de ${arq}" >&2
            exit 1
        fi
    done
done
echo "[OK] Teste 4: OAUTH_ALLOWED_REDIRECT_URIS contem 8443, 8080 e 8081 em .env.example e docker-compose.yml"

echo "=== TODOS OS 4 TESTES PASSARAM ==="
