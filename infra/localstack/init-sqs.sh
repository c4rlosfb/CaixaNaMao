#!/usr/bin/env bash
# =============================================================================
# Bootstrap idempotente das filas SQS no LocalStack (ADR-005 / Issue #19).
# Montado em `/etc/localstack/init/ready.d/init-sqs.sh`.
#
# Cria as duas filas Standard e suas respectivas Dead Letter Queues (DLQ) com
# retenção de 4 dias (345600s) e `maxReceiveCount=3`.
# =============================================================================
set -euo pipefail

RETENCAO="345600"
MAX_RECEIVE="3"

criar_fila_com_dlq() {
    local fila="$1"
    local dlq="${fila}-dlq"

    echo "[init-sqs] Criando DLQ: ${dlq}"
    local dlq_url
    dlq_url="$(awslocal sqs create-queue \
        --queue-name "${dlq}" \
        --attributes "MessageRetentionPeriod=${RETENCAO}" \
        --query 'QueueUrl' --output text)"

    local dlq_arn
    dlq_arn="$(awslocal sqs get-queue-attributes \
        --queue-url "${dlq_url}" \
        --attribute-names QueueArn \
        --query 'Attributes.QueueArn' --output text)"

    local attrs_json
    attrs_json="{\"MessageRetentionPeriod\":\"${RETENCAO}\",\"RedrivePolicy\":\"{\\\"deadLetterTargetArn\\\":\\\"${dlq_arn}\\\",\\\"maxReceiveCount\\\":\\\"${MAX_RECEIVE}\\\"}\"}"

    echo "[init-sqs] Criando fila Standard: ${fila} (DLQ=${dlq_arn})"
    awslocal sqs create-queue \
        --queue-name "${fila}" \
        --attributes "${attrs_json}" \
        >/dev/null
}

criar_fila_com_dlq "caixanamao-pedidos-criados"
criar_fila_com_dlq "caixanamao-estoque-atualizado"
criar_fila_com_dlq "caixanamao-comandos-pedidos"
criar_fila_com_dlq "caixanamao-auditoria-eventos"

echo "[init-sqs] Filas SQS prontas:"
awslocal sqs list-queues
