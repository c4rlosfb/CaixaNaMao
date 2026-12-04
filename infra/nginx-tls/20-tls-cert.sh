#!/bin/sh
# =============================================================================
# Gera um certificado autoassinado na primeira subida, caso nenhum tenha sido
# montado em /etc/nginx/tls (ver scripts/gerar_certificado_tls.sh).
#
# Executado pelo entrypoint oficial da imagem nginx:alpine
# (/docker-entrypoint.d/*.sh) antes de o nginx iniciar.
#
# Variáveis:
#   TLS_COMMON_NAME  CN do certificado (default: caixanamao.local)
#   TLS_SAN          subjectAltName (default: DNS:localhost,IP:127.0.0.1)
#   TLS_DIAS         validade em dias (default: 825)
# =============================================================================
set -eu

CRT="/etc/nginx/tls/server.crt"
KEY="/etc/nginx/tls/server.key"

if [ -s "$CRT" ] && [ -s "$KEY" ]; then
    echo "[tls] usando certificado existente em /etc/nginx/tls"
    exit 0
fi

mkdir -p /etc/nginx/tls

CN="${TLS_COMMON_NAME:-caixanamao.local}"
SAN="${TLS_SAN:-DNS:localhost,IP:127.0.0.1}"
DIAS="${TLS_DIAS:-825}"

echo "[tls] nenhum certificado encontrado; gerando autoassinado (CN=${CN} SAN=${SAN})"
openssl req -x509 -nodes -newkey rsa:2048 -sha256 -days "$DIAS" \
    -subj "/CN=${CN}" \
    -addext "subjectAltName=${SAN}" \
    -keyout "$KEY" -out "$CRT" >/dev/null 2>&1
chmod 600 "$KEY"

echo "[tls] certificado gerado: $CRT (validade ${DIAS} dias)"
