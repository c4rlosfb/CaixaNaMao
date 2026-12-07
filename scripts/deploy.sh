#!/usr/bin/env bash
# =============================================================================
# Deploy de homologação do CaixaNaMão (EC2 t3.micro — ADR-010 / Issue #54).
#
#   bash scripts/deploy.sh                              # sobe a stack e espera os health checks
#   bash scripts/deploy.sh --criar-swap                 # cria Swap 2GB (se ausente) e sobe a stack
#   bash scripts/deploy.sh --pwa-origin https://...     # adiciona origem HTTPS do PWA em CORS_ALLOWED_ORIGINS
#   bash scripts/deploy.sh --down                       # derruba a stack
#   SERVICOS="postgres replicacao-init postgres-replica redis servico-estoque servico-autenticacao servico-pedidos servico-notificacoes frontend-pwa localstack" \
#       SQS_HOMOLOG_ENDPOINT_URL=http://localstack:4566 bash scripts/deploy.sh  # opcional: emula SQS via LocalStack
#
# Pré-requisitos: docker + docker compose (>= 2.24, por causa do `!override`).
# =============================================================================
set -euo pipefail

RAIZ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$RAIZ"

SERVICOS_DEFINIDO="false"
if [ -n "${SERVICOS:-}" ]; then
    SERVICOS_DEFINIDO="true"
fi
SERVICOS="${SERVICOS:-postgres replicacao-init postgres-replica redis servico-estoque servico-autenticacao servico-pedidos servico-notificacoes frontend-pwa}"
ESPERA_SEGUNDOS="${ESPERA_SEGUNDOS:-240}"
CRIAR_SWAP="${CRIAR_SWAP:-false}"
USAR_TLS="${USAR_TLS:-false}"
PWA_ORIGIN="${PWA_ORIGIN:-}"
ACAO="up"
COMPOSE=(docker compose -f docker-compose.yml -f docker-compose.homolog.yml)

usage() {
    cat <<'EOF'
Uso: bash scripts/deploy.sh [opções]

Opções:
  --down                Derruba a stack de homologação
  --tls                 Ativa a borda Nginx TLS (docker-compose.tls.yml — Issue #18) na porta 8443
  --criar-swap          Cria e ativa /swapfile de 2 GB caso a máquina tenha < 2 GB de Swap
  --pwa-origin <URL>    Adiciona origem HTTPS do PWA em CORS_ALLOWED_ORIGINS no .env
  -h, --help            Exibe esta ajuda
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --down)
            ACAO="down"
            shift
            ;;
        --tls)
            USAR_TLS="true"
            shift
            ;;
        --criar-swap)
            CRIAR_SWAP="true"
            shift
            ;;
        --pwa-origin)
            if [ "$#" -lt 2 ] || [ -z "${2:-}" ]; then
                echo "ERRO: a opção --pwa-origin requer uma URL." >&2
                exit 1
            fi
            PWA_ORIGIN="${2%/}"
            shift 2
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

if [ "$USAR_TLS" = "true" ]; then
    COMPOSE+=(-f docker-compose.tls.yml)
    if [ "$SERVICOS_DEFINIDO" = "false" ]; then
        SERVICOS="postgres replicacao-init postgres-replica redis servico-estoque servico-autenticacao servico-pedidos servico-notificacoes edge-tls"
    fi
fi

if [ "$ACAO" = "down" ]; then
    echo "==> derrubando a stack de homologação"
    "${COMPOSE[@]}" down
    exit 0
fi

# --- 1. Docker e Compose ----------------------------------------------------
if ! command -v docker >/dev/null 2>&1; then
    cat >&2 <<'FIM'
ERRO: docker não encontrado. Instale com:
  sudo apt-get update && sudo apt-get install -y docker.io docker-compose-v2
  sudo usermod -aG docker "$USER"     # depois reconecte o SSH
FIM
    exit 1
fi
if ! docker compose version >/dev/null 2>&1; then
    echo "ERRO: 'docker compose' (v2) não disponível. Instale o pacote docker-compose-v2." >&2
    exit 1
fi
echo "==> docker: $(docker --version)"
echo "==> compose: $(docker compose version --short 2>/dev/null || docker compose version | head -1)"

# --- 2. Verificação de Swap (2 GB obrigatório na EC2 t3.micro — ADR-010) ---
if command -v free >/dev/null 2>&1; then
    SWAP_MB="$(free -m | awk '/^Swap:/ {print $2}')"
    SWAP_MB="${SWAP_MB:-0}"
    if [ "$SWAP_MB" -lt 1900 ]; then
        if [ "$CRIAR_SWAP" = "true" ]; then
            echo "==> Swap atual (${SWAP_MB} MB) < 2 GB; criando /swapfile de 2 GB..."
            SUDO=""
            [ "$(id -u)" -ne 0 ] && SUDO="sudo"
            if [ ! -f /swapfile ]; then
                ${SUDO} fallocate -l 2G /swapfile
                ${SUDO} chmod 600 /swapfile
                ${SUDO} mkswap /swapfile
            fi
            ${SUDO} swapon /swapfile || true
            if ! grep -q '^/swapfile ' /etc/fstab 2>/dev/null; then
                echo '/swapfile none swap sw 0 0' | ${SUDO} tee -a /etc/fstab >/dev/null
            fi
            echo "==> Swap ativo: $(free -m | awk '/^Swap:/ {print $2}') MB"
        else
            cat >&2 <<FIM
[AVISO] Swap detectado: ${SWAP_MB} MB (< 2 GB recomendados).
        Em EC2 t3.micro (1 GB RAM), subir a stack sem 2 GB de Swap pode acionar o OOM Killer.
        Rode novamente com --criar-swap ou siga a seção §4.3 de docs/deploy-aws.md.
FIM
        fi
    else
        echo "==> Swap verificado: ${SWAP_MB} MB"
    fi
fi

# --- 3. .env com segredos gerados e CORS_ALLOWED_ORIGINS -------------------
gerar_segredo() { head -c 24 /dev/urandom | od -An -tx1 | tr -d ' \n'; }
if [ ! -f .env ]; then
    echo "==> criando .env a partir de .env.example com segredos aleatórios"
    cp .env.example .env
    chmod 600 .env
    sed -i "s|^POSTGRES_PASSWORD=.*|POSTGRES_PASSWORD=$(gerar_segredo)|" .env
    sed -i "s|^PEDIDOS_DB_PASSWORD=.*|PEDIDOS_DB_PASSWORD=$(gerar_segredo)|" .env
    sed -i "s|^ESTOQUE_DB_PASSWORD=.*|ESTOQUE_DB_PASSWORD=$(gerar_segredo)|" .env
    sed -i "s|^AUTH_DB_PASSWORD=.*|AUTH_DB_PASSWORD=$(gerar_segredo)|" .env
    sed -i "s|^JWT_SECRET=.*|JWT_SECRET=$(gerar_segredo)|" .env
    sed -i "s|^REPLICATION_PASSWORD=.*|REPLICATION_PASSWORD=$(gerar_segredo)|" .env
    sed -i "s|^INTERNAL_AUDIT_TOKEN=.*|INTERNAL_AUDIT_TOKEN=$(gerar_segredo)|" .env
    sed -i "s|^SEED_ADMIN_SENHA=.*|SEED_ADMIN_SENHA=$(gerar_segredo)|" .env
    sed -i "s|^SEED_BARRACA_SENHA=.*|SEED_BARRACA_SENHA=$(gerar_segredo)|" .env
    echo "    .env criado (chmod 600, não versionado) com credenciais rotacionadas. Consulte .env para obter SEED_ADMIN_SENHA/SEED_BARRACA_SENHA."
else
    echo "==> usando o .env existente"
    if ! grep -Eq '^INTERNAL_AUDIT_TOKEN=[[:space:]]*[^[:space:]]+' .env; then
        NOVO_AUDIT_TOKEN="$(gerar_segredo)"
        if grep -q '^INTERNAL_AUDIT_TOKEN=' .env; then
            sed -i "s|^INTERNAL_AUDIT_TOKEN=.*|INTERNAL_AUDIT_TOKEN=${NOVO_AUDIT_TOKEN}|" .env
        else
            echo "INTERNAL_AUDIT_TOKEN=${NOVO_AUDIT_TOKEN}" >> .env
        fi
        echo "==> INTERNAL_AUDIT_TOKEN ausente/vazio no .env existente; gerado automaticamente."
    fi
fi

if [ -n "$PWA_ORIGIN" ]; then
    if grep -q '^CORS_ALLOWED_ORIGINS=' .env; then
        ATUAL_CORS="$(grep '^CORS_ALLOWED_ORIGINS=' .env | head -1 | cut -d'=' -f2-)"
        if ! printf '%s\n' "$ATUAL_CORS" | tr ',' '\n' | grep -qxF "$PWA_ORIGIN"; then
            NOVO_CORS="${ATUAL_CORS:+${ATUAL_CORS},}${PWA_ORIGIN}"
            sed -i "s|^CORS_ALLOWED_ORIGINS=.*|CORS_ALLOWED_ORIGINS=${NOVO_CORS}|" .env
            echo "==> CORS_ALLOWED_ORIGINS atualizado com ${PWA_ORIGIN}"
        fi
    else
        echo "CORS_ALLOWED_ORIGINS=http://localhost:3000,http://localhost:8000,http://localhost:8080,http://localhost:8081,http://127.0.0.1:8081,${PWA_ORIGIN}" >> .env
        echo "==> CORS_ALLOWED_ORIGINS adicionado ao .env com ${PWA_ORIGIN}"
    fi
fi

# --- 4. subindo a stack -----------------------------------------------------
echo "==> docker compose up -d --build ${SERVICOS}"
# shellcheck disable=SC2086
"${COMPOSE[@]}" up -d --build ${SERVICOS}

# --- 5. espera os health checks --------------------------------------------
contem_servico() {
    case " ${SERVICOS} " in
        *" $1 "*) return 0 ;;
        *) return 1 ;;
    esac
}

verificar_health_todos() {
    if contem_servico "servico-pedidos"; then
        curl -fsS http://127.0.0.1:8000/health >/dev/null 2>&1 || return 1
    fi
    if contem_servico "servico-autenticacao"; then
        curl -fsS http://127.0.0.1:8001/health >/dev/null 2>&1 || return 1
    fi
    if contem_servico "servico-estoque"; then
        curl -fsS http://127.0.0.1:8002/health >/dev/null 2>&1 || return 1
    fi
    if contem_servico "servico-notificacoes"; then
        curl -fsS http://127.0.0.1:8003/health >/dev/null 2>&1 || return 1
    fi
    if contem_servico "frontend-pwa"; then
        curl -fsS http://127.0.0.1:8081/healthz >/dev/null 2>&1 || return 1
    fi
    if contem_servico "edge-tls"; then
        curl -fsS http://127.0.0.1:8080/edge-health >/dev/null 2>&1 || return 1
    fi
    return 0
}

echo "==> aguardando os serviços ficarem saudáveis (até ${ESPERA_SEGUNDOS}s)"
inicio="$(date +%s)"
until verificar_health_todos; do
    if [ "$(( $(date +%s) - inicio ))" -gt "$ESPERA_SEGUNDOS" ]; then
        cat >&2 <<FIM
ERRO: os serviços não ficaram saudáveis em ${ESPERA_SEGUNDOS}s. Diagnóstico:
  ${COMPOSE[*]} ps
  ${COMPOSE[*]} logs --tail=80 servico-pedidos servico-autenticacao servico-estoque servico-notificacoes frontend-pwa
FIM
        exit 1
    fi
    sleep 5
done

# IP público pela metadata da EC2 (IMDSv2); se não for EC2, mostra um placeholder.
obter_ip_publico() {
    local token
    token="$(curl -fsS -m 2 -X PUT "http://169.254.169.254/latest/api/token" \
        -H "X-aws-ec2-metadata-token-ttl-seconds: 60" 2>/dev/null || true)"
    if [ -n "$token" ]; then
        curl -fsS -m 2 -H "X-aws-ec2-metadata-token: $token" \
            http://169.254.169.254/latest/meta-data/public-ipv4 2>/dev/null || true
    fi
}
IP_PUBLICO="$(obter_ip_publico)"
IP_PUBLICO="${IP_PUBLICO:-<ip-publico-da-instancia>}"

echo
echo "==================== CaixaNaMão no ar ===================="
"${COMPOSE[@]}" ps
echo
echo "Endpoints locais/EC2:"
if [ "$USAR_TLS" = "true" ]; then
    echo "  Borda TLS (PWA+API): https://${IP_PUBLICO}:8443/  (redirect HTTP em :8080)"
else
    echo "  Pedidos API   : http://${IP_PUBLICO}:8000/health"
    echo "  Auth API      : http://${IP_PUBLICO}:8001/health"
    echo "  PWA (loopback): http://127.0.0.1:8081/  (túnel SSH: ssh -L 8080:127.0.0.1:8081 ubuntu@${IP_PUBLICO})"
fi
echo
echo "Atualizar borda HTTPS do AWS API Gateway (Issue #15):"
echo "  bash scripts/configurar_api_gateway.sh --ec2-host ${IP_PUBLICO} --pwa-origin https://<seu-pwa>"
echo
echo "Auditoria de memória e OOM na t3.micro:"
echo "  free -m && docker stats --no-stream && dmesg | grep -i oom || true"
echo
echo "Derrubar a stack: bash scripts/deploy.sh --down"
echo "=========================================================="
