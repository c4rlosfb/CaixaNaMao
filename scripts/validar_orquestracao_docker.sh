#!/usr/bin/env bash
# =============================================================================
# Validação da orquestração Docker — Issue #21
#
#   bash scripts/validar_orquestracao_docker.sh
#   bash scripts/validar_orquestracao_docker.sh --build
#
# O script valida todas as combinações de compose usadas pelo projeto:
#   - base (desenvolvimento);
#   - base + homologação;
#   - base + TLS;
#   - base + homologação + TLS;
#   - base + demo;
#   - base + homologação + demo.
#
# Para cada combinação ele:
#   1. renderiza o compose com `docker compose config --format json`;
#   2. confere os serviços essenciais;
#   3. detecta portas publicadas em conflito (considerando host_ip e protocolo);
#   4. confere os bind mounts locais;
#   5. confere a lista de serviços do deploy.sh e da unit systemd.
#
# O `--build` opcional também executa `docker compose build` na stack base.
# =============================================================================
set -euo pipefail

RAIZ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$RAIZ"

PYTHON_BIN="${PYTHON:-}"
if [ -z "$PYTHON_BIN" ]; then
    for candidato in python3 python; do
        if command -v "$candidato" >/dev/null 2>&1 &&
            "$candidato" -c 'import sys; raise SystemExit(0 if sys.version_info.major == 3 else 1)' >/dev/null 2>&1; then
            PYTHON_BIN="$candidato"
            break
        fi
    done
    if [ -z "$PYTHON_BIN" ]; then
        echo "ERRO: Python 3 funcional não encontrado no PATH (use PYTHON=...)." >&2
        exit 1
    fi
fi

BUILD="false"
case "${1:-}" in
    --build) BUILD="true" ;;
    -h|--help)
        sed -n '2,27p' "$0"
        exit 0
        ;;
    "") ;;
    *)
        echo "ERRO: parâmetro desconhecido: $1" >&2
        echo "Uso: bash scripts/validar_orquestracao_docker.sh [--build]" >&2
        exit 1
        ;;
esac

# Compose usa ${VAR:?} em vários pontos (e o .env pode não existir em um clone
# limpo). Estes valores são apenas para renderizar a configuração; segredos
# reais continuam vindo do ambiente/.env em execução.
export POSTGRES_PASSWORD="${POSTGRES_PASSWORD:-postgres_dev}"
export PEDIDOS_DB_PASSWORD="${PEDIDOS_DB_PASSWORD:-pedidos_pass}"
export ESTOQUE_DB_PASSWORD="${ESTOQUE_DB_PASSWORD:-estoque_pass}"
export AUTH_DB_PASSWORD="${AUTH_DB_PASSWORD:-auth_pass}"
export REPLICATION_PASSWORD="${REPLICATION_PASSWORD:-replicacao_pass}"
export JWT_SECRET="${JWT_SECRET:-dev-secret-troca-em-producao}"
export INTERNAL_AUDIT_TOKEN="${INTERNAL_AUDIT_TOKEN:-audit-dev-token}"

TMPDIR_TEST="$(mktemp -d)"
trap 'rm -rf "$TMPDIR_TEST"' EXIT

FALHAS=0

validar_config() {
    local nome="$1"
    shift
    local arquivos=("$@")
    local json="$TMPDIR_TEST/compose.json"
    local err="$TMPDIR_TEST/compose.err"
    local args=()

    for arquivo in "${arquivos[@]}"; do
        args+=(-f "$arquivo")
    done

    if ! docker compose "${args[@]}" config --format json >"$json" 2>"$err"; then
        echo "[FALHA] ${nome}: docker compose config falhou" >&2
        cat "$err" >&2
        return 1
    fi

    # No Windows/git-bash, `/tmp/...` é um caminho MSYS que o Python nativo não
    # resolve; convertemos apenas o argumento do JSON para o formato Windows.
    local json_python="$json"
    if command -v cygpath >/dev/null 2>&1; then
        json_python="$(cygpath -w "$json")"
    fi

    if ! "$PYTHON_BIN" - "$json_python" "$nome" <<'PY'
import json
import os
import sys
from pathlib import Path

config_path, nome = sys.argv[1], sys.argv[2]
data = json.load(open(config_path, encoding="utf-8"))
services = data.get("services", {})
erros = []

if "postgres" not in services or "redis" not in services:
    erros.append("serviços de infraestrutura postgres/redis ausentes")

for obrigatorio in (
    "servico-pedidos",
    "servico-estoque",
    "servico-autenticacao",
    "servico-notificacoes",
):
    if obrigatorio not in services:
        erros.append(f"serviço obrigatório ausente: {obrigatorio}")

if "frontend-pwa" not in services and "edge-tls" not in services:
    erros.append("nenhum provedor de PWA ativo (frontend-pwa ou edge-tls)")

publicadas = []
for servico, definicao in services.items():
    for porta in definicao.get("ports", []):
        published = str(porta.get("published", "")).strip()
        if not published:
            continue
        publicadas.append(
            {
                "servico": servico,
                "porta": published,
                "protocolo": porta.get("protocol", "tcp"),
                "host": porta.get("host_ip") or "0.0.0.0",
            }
        )

def colide(a: str, b: str) -> bool:
    if a == b:
        return True
    curinga = {"0.0.0.0", "::", "0:0:0:0:0:0:0:0"}
    return a in curinga or b in curinga

for i, a in enumerate(publicadas):
    for b in publicadas[i + 1 :]:
        if (
            a["porta"] == b["porta"]
            and a["protocolo"] == b["protocolo"]
            and colide(a["host"], b["host"])
        ):
            erros.append(
                f"porta {a['porta']}/{a['protocolo']} publicada por "
                f"{a['servico']} ({a['host']}) e {b['servico']} ({b['host']})"
            )

for servico, definicao in services.items():
    for volume in definicao.get("volumes", []):
        if volume.get("type") != "bind":
            continue
        origem = Path(str(volume.get("source", "")))
        if not origem.exists():
            erros.append(f"bind mount inexistente em {servico}: {origem}")

if erros:
    print(f"[FALHA] {nome}", file=sys.stderr)
    for erro in erros:
        print(f"  - {erro}", file=sys.stderr)
    sys.exit(1)

print(f"[OK] {nome}: {len(services)} serviços, portas e bind mounts consistentes")
PY
    then
        return 1
    fi
}

echo "==> validando combinações de compose"
COMBOS=(
    "base|docker-compose.yml"
    "homolog|docker-compose.yml|docker-compose.homolog.yml"
    "tls|docker-compose.yml|docker-compose.tls.yml"
    "homolog+tls|docker-compose.yml|docker-compose.homolog.yml|docker-compose.tls.yml"
    "tls+replicas|docker-compose.yml|docker-compose.tls.yml|docker-compose.replicas.yml"
    "homolog+tls+replicas|docker-compose.yml|docker-compose.homolog.yml|docker-compose.tls.yml|docker-compose.replicas.yml"
    "demo|docker-compose.yml|docker-compose.demo.yml"
    "homolog+demo|docker-compose.yml|docker-compose.homolog.yml|docker-compose.demo.yml"
)

for combo in "${COMBOS[@]}"; do
    IFS='|' read -r nome arquivo1 arquivo2 arquivo3 arquivo4 <<< "$combo"
    arquivos=("$arquivo1")
    [ -n "${arquivo2:-}" ] && arquivos+=("$arquivo2")
    [ -n "${arquivo3:-}" ] && arquivos+=("$arquivo3")
    [ -n "${arquivo4:-}" ] && arquivos+=("$arquivo4")
    if ! validar_config "$nome" "${arquivos[@]}"; then
        FALHAS=$((FALHAS + 1))
    fi
done

echo "==> conferindo listas de serviços do deploy.sh e da unit systemd"
for alvo in servico-pedidos servico-estoque servico-autenticacao servico-notificacoes frontend-pwa; do
    if ! grep -q "$alvo" scripts/deploy.sh; then
        echo "[FALHA] ${alvo} ausente em scripts/deploy.sh" >&2
        FALHAS=$((FALHAS + 1))
    fi
    if ! grep -q "$alvo" scripts/caixanamao.service; then
        echo "[FALHA] ${alvo} ausente em scripts/caixanamao.service" >&2
        FALHAS=$((FALHAS + 1))
    fi
done

if [ "$BUILD" = "true" ]; then
    echo "==> build da stack base"
    if ! docker compose -f docker-compose.yml build; then
        echo "[FALHA] docker compose build" >&2
        FALHAS=$((FALHAS + 1))
    else
        echo "[OK] build da stack base"
    fi
fi

if [ "$FALHAS" -ne 0 ]; then
    echo "=== ORQUESTRAÇÃO COM ${FALHAS} FALHA(S) ===" >&2
    exit 1
fi

echo "=== ORQUESTRAÇÃO DOCKER VALIDADA ==="
