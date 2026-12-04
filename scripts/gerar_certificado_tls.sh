#!/usr/bin/env bash
# =============================================================================
# Gera o certificado TLS autoassinado da borda Nginx do CaixaNaMão (issue #18).
#
#   bash scripts/gerar_certificado_tls.sh
#   bash scripts/gerar_certificado_tls.sh --host caixanamao.duckdns.org --ip 54.1.2.3
#
# Saída: infra/nginx-tls/certs/server.crt e server.key (NÃO versionados).
# O SAN sempre inclui `localhost` e `127.0.0.1` para a validação local; use
# --host/--ip para acrescentar o host público/IP da EC2 da sessão.
#
# Para um navegador sem aviso de certificado (homologação em máquina própria),
# gere com `mkcert` e copie os arquivos para o mesmo diretório, ou confie no
# certificado autoassinado (ver docs/deploy-aws.md §7).
# =============================================================================
set -euo pipefail

RAIZ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
OUT_DIR="${OUT_DIR:-$RAIZ/infra/nginx-tls/certs}"
DIAS="${DIAS:-825}"
CN="${TLS_COMMON_NAME:-caixanamao.duckdns.org}"
HOSTS=("localhost")
IPS=("127.0.0.1")

uso() {
    cat <<'FIM'
Uso: bash scripts/gerar_certificado_tls.sh [opcoes]

  --host <nome>       acrescenta um DNS ao certificado (pode repetir)
  --ip <endereco>     acrescenta um IP ao SAN (pode repetir)
  --cn <nome>         Common Name do certificado (default: caixanamao.duckdns.org)
  --days <n>          validade em dias (default: 825)
  --out-dir <dir>     diretorio de saida (default: infra/nginx-tls/certs)
  -h, --help          mostra esta ajuda

Exemplo:
  bash scripts/gerar_certificado_tls.sh --host caixanamao.duckdns.org --ip 54.160.220.71
FIM
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --host) HOSTS+=("${2:?--host exige um valor}"); shift 2 ;;
        --ip) IPS+=("${2:?--ip exige um valor}"); shift 2 ;;
        --cn) CN="${2:?--cn exige um valor}"; shift 2 ;;
        --days) DIAS="${2:?--days exige um valor}"; shift 2 ;;
        --out-dir) OUT_DIR="${2:?--out-dir exige um valor}"; shift 2 ;;
        -h|--help) uso; exit 0 ;;
        *) echo "ERRO: opcao desconhecida: $1" >&2; uso >&2; exit 1 ;;
    esac
done

if ! command -v openssl >/dev/null 2>&1; then
    echo "ERRO: openssl nao encontrado no PATH." >&2
    echo "      Ubuntu: sudo apt-get install -y openssl | Windows/git-bash: ja vem no Git." >&2
    exit 1
fi

mkdir -p "$OUT_DIR"

# No Windows (git-bash), openssl.exe é um binário nativo e não entende caminhos
# /c/...; cygpath converte para C:/... quando disponível.
if command -v cygpath >/dev/null 2>&1; then
    OUT_FS="$(cygpath -w "$OUT_DIR")"
else
    OUT_FS="$OUT_DIR"
fi

SAN=""
for host in "${HOSTS[@]}"; do
    SAN="${SAN},DNS:${host}"
done
for ip in "${IPS[@]}"; do
    SAN="${SAN},IP:${ip}"
done
SAN="${SAN#,}"

echo "==> gerando certificado autoassinado"
echo "    CN:  ${CN}"
echo "    SAN: ${SAN}"
echo "    validade: ${DIAS} dias"
echo "    saida: ${OUT_DIR}"

openssl req -x509 -nodes -newkey rsa:2048 -sha256 -days "$DIAS" \
    -subj "/CN=${CN}" \
    -addext "subjectAltName=${SAN}" \
    -keyout "${OUT_FS}/server.key" \
    -out "${OUT_FS}/server.crt" >/dev/null 2>&1

chmod 600 "${OUT_DIR}/server.key" 2>/dev/null || true

echo "==> certificado gerado"
openssl x509 -in "${OUT_FS}/server.crt" -noout -subject -dates -ext subjectAltName
echo
echo "Subir a borda TLS:"
echo "  docker compose -f docker-compose.yml -f docker-compose.tls.yml up -d --build edge-tls"
echo "Verificar:"
echo "  bash scripts/verificar_tls.sh --url https://localhost:8443 --http-url http://localhost:8080 --insecure"
