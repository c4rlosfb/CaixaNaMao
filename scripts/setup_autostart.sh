#!/usr/bin/env bash
# =============================================================================
# Instala e habilita o serviço systemd `caixanamao.service` para auto-start no boot.
# =============================================================================
set -euo pipefail

SERVICE_NAME="caixanamao.service"
SERVICE_DEST="/etc/systemd/system/${SERVICE_NAME}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RAIZ="$(cd "${SCRIPT_DIR}/.." && pwd)"
TEMPLATE="${SCRIPT_DIR}/${SERVICE_NAME}"
TARGET_USER="${SUDO_USER:-$USER}"

echo "==> Configurando inicialização automática do CaixaNaMão no boot via systemd..."

if [ ! -f "$TEMPLATE" ]; then
    echo "ERRO: Arquivo ${TEMPLATE} não encontrado." >&2
    exit 1
fi

if [ ! -f "${RAIZ}/.env" ]; then
    echo "ERRO: Arquivo ${RAIZ}/.env não encontrado." >&2
    echo "Execute 'bash scripts/deploy.sh' antes de configurar o auto-start." >&2
    exit 1
fi

if ! command -v docker >/dev/null 2>&1 || ! docker compose version >/dev/null 2>&1; then
    echo "ERRO: Docker e Docker Compose v2 são obrigatórios." >&2
    exit 1
fi

COMPOSE_VER="$(docker compose version --short 2>/dev/null | sed 's/^v//' || true)"
if [ -n "$COMPOSE_VER" ]; then
    MIN_VER="2.24"
    if [ "$(printf '%s\n%s\n' "$MIN_VER" "$COMPOSE_VER" | sort -V | head -n1)" != "$MIN_VER" ]; then
        echo "ERRO: Docker Compose >= ${MIN_VER} é obrigatório por causa de '!override' (atual: ${COMPOSE_VER})." >&2
        exit 1
    fi
fi

TMP_SERVICE="$(mktemp)"
trap 'rm -f "$TMP_SERVICE"' EXIT
sed -e "s|__WORKDIR__|${RAIZ}|g" -e "s|__USER__|${TARGET_USER}|g" "$TEMPLATE" > "$TMP_SERVICE"

sudo install -m 0644 "$TMP_SERVICE" "$SERVICE_DEST"
sudo systemctl daemon-reload

if command -v systemd-analyze >/dev/null 2>&1; then
    echo "==> Validando sintaxe da unit com systemd-analyze verify..."
    sudo systemd-analyze verify "$SERVICE_DEST" || true
fi

if systemctl is-active --quiet "$SERVICE_NAME"; then
    sudo systemctl enable "$SERVICE_NAME"
    sudo systemctl restart "$SERVICE_NAME"
else
    sudo systemctl enable --now "$SERVICE_NAME"
fi

echo "==> Serviço ${SERVICE_NAME} habilitado e iniciado com sucesso!"
sudo systemctl status "$SERVICE_NAME" --no-pager || true
