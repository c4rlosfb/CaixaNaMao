#!/usr/bin/env bash
# =============================================================================
# Atualiza o subdomínio dinâmico do CaixaNaMão no DuckDNS.
#
# Lê DUCKDNS_TOKEN e DUCKDNS_DOMAIN do ambiente ou, se ausentes, extrai apenas
# essas chaves do arquivo `.env` na raiz do repositório (sem executar `source`).
# =============================================================================
set -euo pipefail

RAIZ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="${RAIZ}/.env"

ler_chave_env() {
    local chave="$1"
    local arquivo="$2"
    [ -f "$arquivo" ] || return 0
    awk -v k="$chave" '
        /^[[:space:]]*#/ || /^[[:space:]]*$/ { next }
        {
            sub(/\r$/, "", $0)
            idx = index($0, "=")
            if (idx > 0 && substr($0, 1, idx - 1) == k) {
                val = substr($0, idx + 1)
                gsub(/^[[:space:]]+|[[:space:]]+$/, "", val)
                if ((val ~ /^".*"$/) || (val ~ /^\x27.*\x27$/)) {
                    val = substr(val, 2, length(val) - 2)
                }
                print val
                exit
            }
        }
    ' "$arquivo"
}

log_sistema() {
    local mensagem="$1"
    if command -v logger >/dev/null 2>&1; then
        logger -t caixanamao-duckdns "$mensagem" || true
    fi
}

if [ -z "${DUCKDNS_TOKEN:-}" ]; then
    DUCKDNS_TOKEN="$(ler_chave_env "DUCKDNS_TOKEN" "$ENV_FILE")"
fi
if [ -z "${DUCKDNS_DOMAIN:-}" ]; then
    DUCKDNS_DOMAIN="$(ler_chave_env "DUCKDNS_DOMAIN" "$ENV_FILE")"
fi

: "${DUCKDNS_TOKEN:?ERRO: defina DUCKDNS_TOKEN no ambiente ou no arquivo .env}"
DUCKDNS_DOMAIN="${DUCKDNS_DOMAIN:-caixanamao}"

URL="https://www.duckdns.org/update?domains=${DUCKDNS_DOMAIN}&token=${DUCKDNS_TOKEN}&ip=&verbose=true"

if ! RESPOSTA="$(curl -fsS --max-time 15 "$URL")"; then
    msg="ERRO ao consultar DuckDNS para ${DUCKDNS_DOMAIN}.duckdns.org"
    echo "$msg" >&2
    log_sistema "$msg"
    exit 1
fi

PRIMEIRA_LINHA="$(printf '%s\n' "$RESPOSTA" | sed -n '1p' | tr -d '\r')"
IP_ATUALIZADO="$(printf '%s\n' "$RESPOSTA" | sed -n '2p' | tr -d '\r')"
STATUS_UPDATE="$(printf '%s\n' "$RESPOSTA" | sed -n '4p' | tr -d '\r')"

if [ "$PRIMEIRA_LINHA" != "OK" ]; then
    msg="ERRO: DuckDNS recusou atualização para ${DUCKDNS_DOMAIN}.duckdns.org (resposta: ${PRIMEIRA_LINHA:-vazia})"
    echo "$msg" >&2
    log_sistema "$msg"
    exit 1
fi

msg="DuckDNS OK (${STATUS_UPDATE:-UPDATED}): ${DUCKDNS_DOMAIN}.duckdns.org -> ${IP_ATUALIZADO:-ip-automatico} (URL: http://${DUCKDNS_DOMAIN}.duckdns.org:8000/)"
echo "$msg"
log_sistema "$msg"
