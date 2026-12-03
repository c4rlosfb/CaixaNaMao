#!/usr/bin/env bash
# =============================================================================
# Provisiona observabilidade no AWS CloudWatch para o CaixaNaMão (Issue #17):
#   - Log Groups (/caixanamao/ec2/syslog e /caixanamao/ec2/app) com retenção 7d
#   - CloudWatch Alarms (CPU >= 70% e StatusCheckFailed >= 1)
#   - CloudWatch Dashboard (CaixaNaMao-Observabilidade)
# =============================================================================
set -euo pipefail

REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-us-east-1}}"
INSTANCE_ID=""
RETENTION_DAYS="7"
DASHBOARD_NAME="CaixaNaMao-Observabilidade"
ALARM_CPU="caixanamao-ec2-cpu-alta"
ALARM_STATUS="caixanamao-ec2-status-check"
LOG_GROUP_SYSLOG="/caixanamao/ec2/syslog"
LOG_GROUP_APP="/caixanamao/ec2/app"
DRY_RUN="false"
CLEANUP="false"

usage() {
    cat <<'EOF'
Uso: bash scripts/configurar_cloudwatch.sh [opções]

Opções:
  --instance-id <i-...>   ID da instância EC2 monitorada (obrigatório fora de --cleanup)
  --region <REGION>       Região AWS (padrão: us-east-1)
  --retention-days <N>    Retenção de logs em dias (padrão: 7)
  --dry-run               Simula os comandos sem alterar recursos na AWS
  --cleanup               Remove alarmes, dashboard e log groups criados
  -h, --help              Exibe esta ajuda
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --instance-id)
            INSTANCE_ID="${2:-}"
            shift 2
            ;;
        --region)
            REGION="${2:-}"
            shift 2
            ;;
        --retention-days)
            RETENTION_DAYS="${2:-}"
            shift 2
            ;;
        --dry-run)
            DRY_RUN="true"
            shift
            ;;
        --cleanup)
            CLEANUP="true"
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "ERRO: opção desconhecida: $1" >&2
            usage >&2
            exit 1
            ;;
    esac
done

if [ "$CLEANUP" != "true" ] && [ -z "$INSTANCE_ID" ]; then
    echo "ERRO: informe --instance-id <i-...> (ou use --cleanup)." >&2
    exit 1
fi

DASHBOARD_BODY=$(cat <<EOF
{
  "widgets": [
    {
      "type": "metric",
      "x": 0,
      "y": 0,
      "width": 12,
      "height": 6,
      "properties": {
        "title": "EC2 CPU Utilization (%)",
        "region": "${REGION}",
        "stat": "Average",
        "period": 60,
        "metrics": [["AWS/EC2", "CPUUtilization", "InstanceId", "${INSTANCE_ID:-i-placeholder}"]]
      }
    },
    {
      "type": "metric",
      "x": 12,
      "y": 0,
      "width": 12,
      "height": 6,
      "properties": {
        "title": "Memoria & Swap t3.micro (CloudWatch Agent)",
        "region": "${REGION}",
        "stat": "Average",
        "period": 60,
        "metrics": [
          ["CaixaNaMao/EC2", "mem_used_percent", "InstanceId", "${INSTANCE_ID:-i-placeholder}"],
          ["CaixaNaMao/EC2", "swap_used_percent", "InstanceId", "${INSTANCE_ID:-i-placeholder}"]
        ]
      }
    },
    {
      "type": "metric",
      "x": 0,
      "y": 6,
      "width": 12,
      "height": 6,
      "properties": {
        "title": "Network In / Out (Bytes)",
        "region": "${REGION}",
        "stat": "Sum",
        "period": 60,
        "metrics": [
          ["AWS/EC2", "NetworkIn", "InstanceId", "${INSTANCE_ID:-i-placeholder}"],
          ["AWS/EC2", "NetworkOut", "InstanceId", "${INSTANCE_ID:-i-placeholder}"]
        ]
      }
    },
    {
      "type": "metric",
      "x": 12,
      "y": 6,
      "width": 12,
      "height": 6,
      "properties": {
        "title": "EC2 StatusCheckFailed",
        "region": "${REGION}",
        "stat": "Maximum",
        "period": 60,
        "metrics": [["AWS/EC2", "StatusCheckFailed", "InstanceId", "${INSTANCE_ID:-i-placeholder}"]]
      }
    }
  ]
}
EOF
)

if [ "$DRY_RUN" = "true" ]; then
    echo "==================== [DRY-RUN] AWS CloudWatch ===================="
    echo "Região         : ${REGION}"
    echo "InstanceId     : ${INSTANCE_ID:-<cleanup>}"
    echo "Log Groups     : ${LOG_GROUP_SYSLOG}, ${LOG_GROUP_APP} (retenção ${RETENTION_DAYS}d)"
    echo "Alarmes        : ${ALARM_CPU} (>=70%), ${ALARM_STATUS} (>=1)"
    echo "Dashboard      : ${DASHBOARD_NAME}"
    echo "Ação           : $([ "$CLEANUP" = "true" ] && echo "CLEANUP" || echo "PROVISIONAR/ATUALIZAR")"
    echo "=================================================================="
    exit 0
fi

if ! command -v aws >/dev/null 2>&1; then
    echo "ERRO: AWS CLI v2 ('aws') não encontrado no PATH." >&2
    exit 1
fi

if [ "$CLEANUP" = "true" ]; then
    echo "==> Removendo alarmes, dashboard e log groups no CloudWatch (${REGION})..."
    aws cloudwatch delete-alarms --region "$REGION" --alarm-names "$ALARM_CPU" "$ALARM_STATUS" || true
    aws cloudwatch delete-dashboards --region "$REGION" --dashboard-names "$DASHBOARD_NAME" || true
    aws logs delete-log-group --region "$REGION" --log-group-name "$LOG_GROUP_SYSLOG" || true
    aws logs delete-log-group --region "$REGION" --log-group-name "$LOG_GROUP_APP" || true
    echo "==> Recursos CloudWatch removidos."
    exit 0
fi

garantir_log_group() {
    local lg="$1"
    aws logs create-log-group --region "$REGION" --log-group-name "$lg" 2>/dev/null || true
    aws logs put-retention-policy --region "$REGION" --log-group-name "$lg" --retention-in-days "$RETENTION_DAYS"
}

echo "==> Configurando Log Groups (${RETENTION_DAYS} dias de retenção)..."
garantir_log_group "$LOG_GROUP_SYSLOG"
garantir_log_group "$LOG_GROUP_APP"

echo "==> Configurando Alarmes CloudWatch para ${INSTANCE_ID}..."
aws cloudwatch put-metric-alarm \
    --region "$REGION" \
    --alarm-name "$ALARM_CPU" \
    --alarm-description "CPU acima de 70% por 2 minutos na instância CaixaNaMão" \
    --namespace "AWS/EC2" \
    --metric-name "CPUUtilization" \
    --dimensions "Name=InstanceId,Value=${INSTANCE_ID}" \
    --statistic Average \
    --period 60 \
    --evaluation-periods 2 \
    --threshold 70 \
    --comparison-operator GreaterThanOrEqualToThreshold

aws cloudwatch put-metric-alarm \
    --region "$REGION" \
    --alarm-name "$ALARM_STATUS" \
    --alarm-description "Falha de StatusCheck na instância EC2 do CaixaNaMão" \
    --namespace "AWS/EC2" \
    --metric-name "StatusCheckFailed" \
    --dimensions "Name=InstanceId,Value=${INSTANCE_ID}" \
    --statistic Maximum \
    --period 60 \
    --evaluation-periods 2 \
    --threshold 1 \
    --comparison-operator GreaterThanOrEqualToThreshold

echo "==> Publicando Dashboard '${DASHBOARD_NAME}'..."
aws cloudwatch put-dashboard \
    --region "$REGION" \
    --dashboard-name "$DASHBOARD_NAME" \
    --dashboard-body "$DASHBOARD_BODY" >/dev/null

echo "==> CloudWatch configurado com sucesso na região ${REGION}!"
