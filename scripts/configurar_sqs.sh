#!/usr/bin/env bash
# =============================================================================
# Provisionamento idempotente das filas AWS SQS (ou LocalStack) — Issue #19.
#
# Cria (ou atualiza atributos de) as filas Standard definidas no ADR-005 com
# Dead Letter Queues (DLQ), retenção de 4 dias (345600s) e maxReceiveCount=3:
#   - caixanamao-pedidos-criados      (+ caixanamao-pedidos-criados-dlq)
#   - caixanamao-estoque-atualizado   (+ caixanamao-estoque-atualizado-dlq)
#   - caixanamao-comandos-pedidos     (+ caixanamao-comandos-pedidos-dlq)
#   - caixanamao-auditoria-eventos    (+ caixanamao-auditoria-eventos-dlq)
#
# Uso:
#   bash scripts/configurar_sqs.sh --dry-run
#   bash scripts/configurar_sqs.sh --region us-east-1
#   bash scripts/configurar_sqs.sh --endpoint-url http://localhost:4566
# =============================================================================
set -euo pipefail

REGION="${AWS_DEFAULT_REGION:-us-east-1}"
ENDPOINT_URL=""
DRY_RUN="false"
RETENCAO="345600"
MAX_RECEIVE="3"
FILAS=(
    "caixanamao-pedidos-criados"
    "caixanamao-estoque-atualizado"
    "caixanamao-comandos-pedidos"
    "caixanamao-auditoria-eventos"
)

usage() {
    cat <<'EOF'
Uso: bash scripts/configurar_sqs.sh [opções]

Opções:
  --region <REGIAO>         Região AWS (default: us-east-1)
  --endpoint-url <URL>      Endpoint customizado (ex.: http://localhost:4566 para LocalStack)
  --dry-run                 Apenas imprime as operações sem chamar a AWS
  -h, --help                Exibe esta ajuda
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --region)
            [ "$#" -ge 2 ] && [ -n "${2:-}" ] || { echo "ERRO: --region requer valor." >&2; exit 1; }
            REGION="$2"
            shift 2
            ;;
        --endpoint-url)
            [ "$#" -ge 2 ] && [ -n "${2:-}" ] || { echo "ERRO: --endpoint-url requer valor." >&2; exit 1; }
            ENDPOINT_URL="$2"
            shift 2
            ;;
        --dry-run)
            DRY_RUN="true"
            shift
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

AWS_ARGS=(aws --region "${REGION}" sqs)
if [ -n "${ENDPOINT_URL}" ]; then
    AWS_ARGS+=(--endpoint-url "${ENDPOINT_URL}")
fi

if [ "${DRY_RUN}" = "true" ]; then
    echo "==================== [DRY-RUN] AWS SQS (ADR-005 / Issue #19) ===================="
    echo "Região        : ${REGION}"
    echo "Endpoint      : ${ENDPOINT_URL:-AWS SQS oficial}"
    echo "Retenção      : ${RETENCAO}s (4 dias)"
    echo "RedrivePolicy : maxReceiveCount=${MAX_RECEIVE}"
    for fila in "${FILAS[@]}"; do
        echo "Fila + DLQ    : ${fila} -> ${fila}-dlq"
    done
    echo "================================================================================="
    exit 0
fi

if ! command -v aws >/dev/null 2>&1; then
    echo "ERRO: AWS CLI ('aws') não encontrado." >&2
    exit 1
fi

garantir_fila() {
    local nome="$1"
    local attrs_json="$2"
    local url

    if url="$("${AWS_ARGS[@]}" get-queue-url --queue-name "${nome}" --query 'QueueUrl' --output text 2>/dev/null)"; then
        "${AWS_ARGS[@]}" set-queue-attributes \
            --queue-url "${url}" \
            --attributes "${attrs_json}" >/dev/null
    else
        url="$("${AWS_ARGS[@]}" create-queue \
            --queue-name "${nome}" \
            --attributes "${attrs_json}" \
            --query 'QueueUrl' --output text)"
    fi
    printf '%s' "${url}"
}

for fila in "${FILAS[@]}"; do
    dlq="${fila}-dlq"
    echo "==> Garantindo DLQ: ${dlq}"
    dlq_attrs="{\"MessageRetentionPeriod\":\"${RETENCAO}\"}"
    dlq_url="$(garantir_fila "${dlq}" "${dlq_attrs}")"

    dlq_arn="$("${AWS_ARGS[@]}" get-queue-attributes \
        --queue-url "${dlq_url}" \
        --attribute-names QueueArn \
        --query 'Attributes.QueueArn' --output text)"

    attrs_json="{\"MessageRetentionPeriod\":\"${RETENCAO}\",\"RedrivePolicy\":\"{\\\"deadLetterTargetArn\\\":\\\"${dlq_arn}\\\",\\\"maxReceiveCount\\\":\\\"${MAX_RECEIVE}\\\"}\"}"

    echo "==> Garantindo fila Standard: ${fila} (DLQ=${dlq_arn})"
    queue_url="$(garantir_fila "${fila}" "${attrs_json}")"
    echo "    OK: ${queue_url}"
done

echo "==> Provisionamento SQS concluído."
