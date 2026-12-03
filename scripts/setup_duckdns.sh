#!/usr/bin/env bash
# =============================================================================
# Instala (ou remove) o agendamento automático do DuckDNS no crontab do usuário.
#
#   bash scripts/setup_duckdns.sh              # valida .env, testa e instala cron
#   bash scripts/setup_duckdns.sh --skip-test  # instala cron sem chamar a API agora
#   bash scripts/setup_duckdns.sh --remove     # remove as entradas do crontab
# =============================================================================
set -euo pipefail

RAIZ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
UPDATE_SCRIPT="${RAIZ}/scripts/duckdns_update.sh"
MARCADOR="# caixanamao-duckdns"
SKIP_TEST="false"
REMOVER="false"

for arg in "$@"; do
    case "$arg" in
        --skip-test)
            SKIP_TEST="true"
            ;;
        --remove)
            REMOVER="true"
            ;;
        -h|--help)
            echo "Uso: bash scripts/setup_duckdns.sh [--skip-test] [--remove]"
            exit 0
            ;;
        *)
            echo "ERRO: opção desconhecida: $arg" >&2
            exit 1
            ;;
    esac
done

if ! command -v crontab >/dev/null 2>&1; then
    echo "ERRO: comando 'crontab' não encontrado neste ambiente." >&2
    exit 1
fi

CRON_ATUAL="$(crontab -l 2>/dev/null || true)"
CRON_FILTRADO="$(printf '%s\n' "$CRON_ATUAL" | grep -v "$MARCADOR" || true)"

if [ "$REMOVER" = "true" ]; then
    printf '%s\n' "$CRON_FILTRADO" | sed '/^[[:space:]]*$/d' | crontab - || true
    echo "==> Entradas do DuckDNS removidas do crontab."
    exit 0
fi

if [ ! -f "$UPDATE_SCRIPT" ]; then
    echo "ERRO: script $UPDATE_SCRIPT não encontrado." >&2
    exit 1
fi

chmod +x "$UPDATE_SCRIPT"

if [ ! -f "${RAIZ}/.env" ]; then
    echo "ERRO: arquivo ${RAIZ}/.env não encontrado. Execute 'bash scripts/deploy.sh' ou copie .env.example antes." >&2
    exit 1
fi

if ! grep -q '^DUCKDNS_TOKEN=.\+' "${RAIZ}/.env"; then
    echo "ERRO: DUCKDNS_TOKEN não está preenchido em ${RAIZ}/.env." >&2
    exit 1
fi

if [ "$SKIP_TEST" != "true" ]; then
    echo "==> Validando atualização no DuckDNS..."
    "$UPDATE_SCRIPT"
fi

CRON_REBOOT="@reboot ${UPDATE_SCRIPT} >/tmp/caixanamao-duckdns.log 2>&1 ${MARCADOR}"
CRON_PERIODICO="*/5 * * * * ${UPDATE_SCRIPT} >/tmp/caixanamao-duckdns.log 2>&1 ${MARCADOR}"

{
    if [ -n "$CRON_FILTRADO" ]; then
        printf '%s\n' "$CRON_FILTRADO"
    fi
    printf '%s\n' "$CRON_REBOOT"
    printf '%s\n' "$CRON_PERIODICO"
} | crontab -

echo "==> Crontab atualizado com sucesso:"
crontab -l | grep "$MARCADOR"
