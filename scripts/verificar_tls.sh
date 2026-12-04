#!/usr/bin/env bash
# =============================================================================
# Verifica a borda HTTPS do CaixaNaMão (issue #18) — TLS, redirect, headers,
# Service Worker e APIs trafegando por HTTPS.
#
#   bash scripts/verificar_tls.sh
#   bash scripts/verificar_tls.sh --url https://localhost:8443 \
#                                 --http-url http://localhost:8080 --insecure
#   bash scripts/verificar_tls.sh --url https://caixanamao.duckdns.org:8443 \
#                                 --http-url http://caixanamao.duckdns.org:8080
#
# --insecure  aceita o certificado autoassinado (não use contra produção real).
# --origin    origem do preflight CORS (default: a própria --url).
#
# Sai com código != 0 se qualquer verificação obrigatória falhar.
# =============================================================================
set -euo pipefail

URL="https://localhost:8443"
HTTP_URL="http://localhost:8080"
INSECURE=0
ORIGIN=""

uso() {
    cat <<'FIM'
Uso: bash scripts/verificar_tls.sh [opcoes]

  --url <https://host:porta>       borda HTTPS (default: https://localhost:8443)
  --http-url <http://host:porta>   borda HTTP que deve redirecionar (default: http://localhost:8080)
  --origin <origem>                origem do preflight CORS (default: --url)
  --insecure                       aceita certificado autoassinado
  -h, --help                       mostra esta ajuda
FIM
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --url) URL="${2:?--url exige um valor}"; shift 2 ;;
        --http-url) HTTP_URL="${2:?--http-url exige um valor}"; shift 2 ;;
        --origin) ORIGIN="${2:?--origin exige um valor}"; shift 2 ;;
        --insecure) INSECURE=1; shift ;;
        -h|--help) uso; exit 0 ;;
        *) echo "ERRO: opcao desconhecida: $1" >&2; uso >&2; exit 1 ;;
    esac
done

URL="${URL%/}"
HTTP_URL="${HTTP_URL%/}"
ORIGIN="${ORIGIN:-$URL}"

HOSTPORT="${URL#https://}"
HOSTPORT="${HOSTPORT%%/*}"
HOST="${HOSTPORT%%:*}"
if [ "$HOSTPORT" = "$HOST" ]; then
    PORT=443
else
    PORT="${HOSTPORT##*:}"
fi

# -k só quando explicitamente pedido (certificado autoassinado).
CURL_FLAGS=()
if [ "$INSECURE" -eq 1 ]; then
    CURL_FLAGS=(-k)
fi

# `/dev/null` não existe para o curl nativo do Windows (git-bash): usa NUL.
case "$(uname -s 2>/dev/null || echo)" in
    MINGW*|MSYS*|CYGWIN*) DEVNULL="NUL" ;;
    *) DEVNULL="/dev/null" ;;
esac

FALHAS=0
ok() { echo "  [OK]    $1"; }
falha() { echo "  [FALHA] $1"; FALHAS=$((FALHAS + 1)); }
aviso() { echo "  [AVISO] $1"; }
cabecalho() { echo; echo "== $1"; }

# --- 1. HTTP -> HTTPS --------------------------------------------------------
cabecalho "1. Redirecionamento HTTP -> HTTPS"
CODIGO_HTTP="$(curl -sS --max-time 10 -o "$DEVNULL" -w '%{http_code}' "${HTTP_URL}/" || true)"
DESTINO="$(curl -sS --max-time 10 -o "$DEVNULL" -w '%{redirect_url}' "${HTTP_URL}/" || true)"
if [ "$CODIGO_HTTP" = "301" ] || [ "$CODIGO_HTTP" = "308" ]; then
    ok "HTTP ${HTTP_URL}/ responde ${CODIGO_HTTP}"
else
    falha "HTTP ${HTTP_URL}/ respondeu ${CODIGO_HTTP:-<sem resposta>} (esperado 301/308)"
fi
case "$DESTINO" in
    https://*) ok "redirect aponta para ${DESTINO}" ;;
    *) falha "redirect nao aponta para HTTPS: ${DESTINO:-<vazio>}" ;;
esac

# --- 2. Cabecalhos de seguranca ---------------------------------------------
cabecalho "2. Cabecalhos de seguranca"
HEADERS="$(curl -sS --max-time 10 "${CURL_FLAGS[@]}" -D - -o "$DEVNULL" "${URL}/" || true)"
if echo "$HEADERS" | grep -qi '^strict-transport-security:.*max-age='; then
    ok "Strict-Transport-Security presente"
else
    falha "Strict-Transport-Security ausente"
fi
if echo "$HEADERS" | grep -qi '^x-content-type-options:[[:space:]]*nosniff'; then
    ok "X-Content-Type-Options: nosniff"
else
    falha "X-Content-Type-Options: nosniff ausente"
fi
if echo "$HEADERS" | grep -qi '^x-frame-options:[[:space:]]*DENY'; then
    ok "X-Frame-Options: DENY"
else
    falha "X-Frame-Options: DENY ausente"
fi

# --- 3. Versoes de TLS -------------------------------------------------------
cabecalho "3. Versoes de TLS (>= 1.2)"
PROTO12="$(echo | openssl s_client -connect "${HOST}:${PORT}" -servername "$HOST" -tls1_2 2>/dev/null | grep -m1 -i 'Protocol *:' || true)"
PROTO13="$(echo | openssl s_client -connect "${HOST}:${PORT}" -servername "$HOST" -tls1_3 2>/dev/null | grep -m1 -i 'Protocol *:' || true)"
case "$PROTO12" in *TLSv1.2*) ok "TLS 1.2 aceito" ;; *) falha "TLS 1.2 nao aceito (${PROTO12:-sem resposta})" ;; esac
case "$PROTO13" in *TLSv1.3*) ok "TLS 1.3 aceito" ;; *) aviso "TLS 1.3 nao aceito (${PROTO13:-sem resposta}) — nao bloqueante, 1.2 ja atende" ;; esac

SAIDA11="$(echo | openssl s_client -connect "${HOST}:${PORT}" -servername "$HOST" -tls1_1 -cipher 'DEFAULT@SECLEVEL=0' 2>&1 || true)"
# O s_client imprime o bloco de sessão mesmo quando o handshake falha; o que
# prova a recusa é o servidor não ter negociado cipher ("0000"/"(NONE)") e/ou
# ter respondido com alert protocol version.
CIPHER11="$(printf '%s\n' "$SAIDA11" | grep -m1 -E '^[[:space:]]+Cipher[[:space:]]*:' | sed 's/.*: //' | tr -d '\r' || true)"
if [ "$CIPHER11" = "0000" ] || [ "$CIPHER11" = "(NONE)" ]; then
    ok "TLS 1.0/1.1 recusado (servidor respondeu alert protocol version)"
elif [ -z "$CIPHER11" ]; then
    aviso "nao foi possivel concluir o teste de TLS 1.1 com este cliente OpenSSL"
elif echo "$SAIDA11" | grep -qiE 'alert protocol version|handshake failure|no peer certificate'; then
    ok "TLS 1.0/1.1 recusado"
else
    falha "servidor aceitou TLS 1.1 (cipher negociada: ${CIPHER11}) — deve ser recusado"
fi

# --- 4. PWA e Service Worker -------------------------------------------------
cabecalho "4. PWA servido por HTTPS (Service Worker exige Contexto Seguro)"
for caminho in / /index.html /styles.css /js/app.js /js/db.js /js/api.js /manifest.json /icons/icon-192.svg; do
    STATUS="$(curl -sS --max-time 10 "${CURL_FLAGS[@]}" -o "$DEVNULL" -w '%{http_code}' "${URL}${caminho}" || true)"
    if [ "$STATUS" = "200" ]; then
        ok "${caminho} -> 200"
    else
        falha "${caminho} -> ${STATUS:-<sem resposta>} (esperado 200)"
    fi
done

STATUS_SW="$(curl -sS --max-time 10 "${CURL_FLAGS[@]}" -o "$DEVNULL" -w '%{http_code}' "${URL}/sw.js" || true)"
TIPO_SW="$(curl -sS --max-time 10 "${CURL_FLAGS[@]}" -o "$DEVNULL" -w '%{content_type}' "${URL}/sw.js" || true)"
if [ "$STATUS_SW" = "200" ] && echo "$TIPO_SW" | grep -qi 'javascript'; then
    ok "sw.js servido como JavaScript (${TIPO_SW})"
else
    falha "sw.js status=${STATUS_SW:-<sem resposta>} content-type=${TIPO_SW:-<vazio>}"
fi
if curl -sS --max-time 10 "${CURL_FLAGS[@]}" "${URL}/sw.js" | grep -q 'CACHE_NAME'; then
    ok "sw.js responde com o conteudo esperado do Service Worker"
else
    falha "sw.js nao parece ser o Service Worker do PWA"
fi

# --- 5. APIs por HTTPS -------------------------------------------------------
cabecalho "5. APIs por HTTPS (mesma origem, sem Mixed Content)"
STATUS_EDGE="$(curl -sS --max-time 10 "${CURL_FLAGS[@]}" -o "$DEVNULL" -w '%{http_code}' "${URL}/edge-health" || true)"
[ "$STATUS_EDGE" = "200" ] && ok "/edge-health -> 200" || falha "/edge-health -> ${STATUS_EDGE:-<sem resposta>}"

STATUS_HEALTH="$(curl -sS --max-time 10 "${CURL_FLAGS[@]}" -o "$DEVNULL" -w '%{http_code}' "${URL}/health" || true)"
[ "$STATUS_HEALTH" = "200" ] && ok "/health (servico-pedidos) -> 200" || falha "/health -> ${STATUS_HEALTH:-<sem resposta>}"

STATUS_LOGIN="$(curl -sS --max-time 10 "${CURL_FLAGS[@]}" -o "$DEVNULL" -w '%{http_code}' \
    -X POST "${URL}/auth/login" -H 'Content-Type: application/json' \
    -d '{"login":"__verificacao_tls__","senha":"__invalida__"}' || true)"
case "$STATUS_LOGIN" in
    400|401|403|422) ok "/auth/login respondeu ${STATUS_LOGIN} por HTTPS (credencial invalida, como esperado)" ;;
    000|"") falha "/auth/login nao respondeu por HTTPS" ;;
    *) falha "/auth/login respondeu ${STATUS_LOGIN} (esperado 401/422)" ;;
esac

# Preflight CORS com a origem do PWA
PREFLIGHT_HEADERS="$(curl -sS --max-time 10 "${CURL_FLAGS[@]}" -D - -o "$DEVNULL" \
    -X OPTIONS "${URL}/auth/login" \
    -H "Origin: ${ORIGIN}" \
    -H 'Access-Control-Request-Method: POST' \
    -H 'Access-Control-Request-Headers: Authorization,Content-Type,X-Correlation-ID,Idempotency-Key,X-Terminal-ID' || true)"
STATUS_PREFLIGHT="$(printf '%s' "$PREFLIGHT_HEADERS" | head -n1 | awk '{print $2}')"
if [ "$STATUS_PREFLIGHT" = "200" ] || [ "$STATUS_PREFLIGHT" = "204" ]; then
    if printf '%s' "$PREFLIGHT_HEADERS" | grep -qi '^access-control-allow-origin:'; then
        ok "preflight CORS ${STATUS_PREFLIGHT} com Access-Control-Allow-Origin"
    else
        falha "preflight ${STATUS_PREFLIGHT} sem Access-Control-Allow-Origin (ajuste CORS_ALLOWED_ORIGINS)"
    fi
else
    falha "preflight CORS respondeu ${STATUS_PREFLIGHT:-<sem resposta>} (esperado 200/204)"
fi

# Endpoints da issue #52: se ainda nao existirem, a chamada deve ao menos
# trafegar por TLS (resposta HTTP, nunca erro de conexao).
for caminho in /estoque/cotas/alocar /pedidos/sincronizar-offline; do
    STATUS="$(curl -sS --max-time 10 "${CURL_FLAGS[@]}" -o "$DEVNULL" -w '%{http_code}' \
        -X POST "${URL}${caminho}" -H 'Content-Type: application/json' -d '{}' || true)"
    case "$STATUS" in
        000|"") falha "${caminho} nao respondeu por HTTPS" ;;
        404) aviso "${caminho} -> 404 (endpoint da issue #52 ainda nao implementado; transporte TLS OK)" ;;
        *) ok "${caminho} -> ${STATUS} por HTTPS" ;;
    esac
done

# --- Resumo ------------------------------------------------------------------
echo
if [ "$FALHAS" -eq 0 ]; then
    echo "==> VERIFICACAO TLS OK: nenhuma falha (avisos nao bloqueiam)."
    exit 0
fi
echo "==> VERIFICACAO TLS FALHOU: ${FALHAS} verificacao(oes) obrigatoria(s) com falha." >&2
exit 1
