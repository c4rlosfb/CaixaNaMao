#!/usr/bin/env bash
# =============================================================================
# Provisiona Launch Template + Auto Scaling Group (t3.micro) e política de
# Target Tracking por CPU no AWS Academy Sandbox (Issue #17).
# =============================================================================
set -euo pipefail

RAIZ="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
USERDATA_FILE="${RAIZ}/infra/aws/ec2-userdata.sh"

REGION="${AWS_REGION:-${AWS_DEFAULT_REGION:-us-east-1}}"
LT_NAME="caixanamao-lt"
ASG_NAME="caixanamao-asg"
POLICY_NAME="caixanamao-cpu-target"
AMI_ID=""
SG_ID=""
SUBNET_IDS=""
KEY_NAME=""
IAM_INSTANCE_PROFILE="LabInstanceProfile"
INSTANCE_TYPE="t3.micro"
MIN_SIZE="1"
DESIRED_CAPACITY="1"
MAX_SIZE="2"
CPU_TARGET="70"
DRY_RUN="false"
CLEANUP="false"

usage() {
    cat <<'EOF'
Uso: bash scripts/configurar_autoscaling.sh [opções]

Opções obrigatórias (fora de --cleanup):
  --ami-id <ami-...>               AMI Ubuntu Server 24.04/22.04 LTS
  --sg-id <sg-...>                 Security Group (caixanamao-homolog-sg)
  --subnet-ids <s1,s2>             Lista de Subnet IDs separada por vírgula

Opções adicionais:
  --key-name <NOME>                Nome do Key Pair EC2 (opcional)
  --iam-instance-profile <NOME>    Instance Profile para CloudWatch Agent (padrão: LabInstanceProfile; use 'none' para omitir)
  --instance-type <TIPO>           Tipo de instância (padrão: t3.micro)
  --min-size <N>                   Capacidade mínima do ASG (padrão: 1)
  --desired-capacity <N>           Capacidade desejada inicial (padrão: 1)
  --max-size <N>                   Capacidade máxima do ASG (padrão: 2; recomenda-se 1 para stack stateful sem ALB)
  --cpu-target <PCT>               Alvo de CPU para Target Tracking (padrão: 70)
  --region <REGION>                Região AWS (padrão: us-east-1)
  --dry-run                        Simula os comandos sem alterar recursos na AWS
  --cleanup                        Remove ASG e Launch Template
  -h, --help                       Exibe esta ajuda
EOF
}

while [ "$#" -gt 0 ]; do
    case "$1" in
        --ami-id) AMI_ID="${2:-}"; shift 2 ;;
        --sg-id) SG_ID="${2:-}"; shift 2 ;;
        --subnet-ids) SUBNET_IDS="${2:-}"; shift 2 ;;
        --key-name) KEY_NAME="${2:-}"; shift 2 ;;
        --iam-instance-profile) IAM_INSTANCE_PROFILE="${2:-}"; shift 2 ;;
        --instance-type) INSTANCE_TYPE="${2:-}"; shift 2 ;;
        --min-size) MIN_SIZE="${2:-}"; shift 2 ;;
        --desired-capacity) DESIRED_CAPACITY="${2:-}"; shift 2 ;;
        --max-size) MAX_SIZE="${2:-}"; shift 2 ;;
        --cpu-target) CPU_TARGET="${2:-}"; shift 2 ;;
        --region) REGION="${2:-}"; shift 2 ;;
        --dry-run) DRY_RUN="true"; shift ;;
        --cleanup) CLEANUP="true"; shift ;;
        -h|--help) usage; exit 0 ;;
        *)
            echo "ERRO: opção desconhecida: $1" >&2
            usage >&2
            exit 1
            ;;
    esac
done

if [ "$CLEANUP" != "true" ]; then
    if [ -z "$AMI_ID" ] || [ -z "$SG_ID" ] || [ -z "$SUBNET_IDS" ]; then
        echo "ERRO: informe --ami-id, --sg-id e --subnet-ids (ou use --cleanup)." >&2
        exit 1
    fi
    if [ ! -f "$USERDATA_FILE" ]; then
        echo "ERRO: arquivo ${USERDATA_FILE} não encontrado." >&2
        exit 1
    fi
fi

if [ "$DRY_RUN" = "true" ]; then
    echo "==================== [DRY-RUN] AWS Auto Scaling ===================="
    echo "Região           : ${REGION}"
    echo "Launch Template  : ${LT_NAME} (${INSTANCE_TYPE}, AMI=${AMI_ID:-<cleanup>}, SG=${SG_ID:-<cleanup>})"
    echo "Instance Profile : ${IAM_INSTANCE_PROFILE}"
    echo "Auto Scaling Grp : ${ASG_NAME} (min=${MIN_SIZE}, desired=${DESIRED_CAPACITY}, max=${MAX_SIZE})"
    echo "Subnets          : ${SUBNET_IDS:-<cleanup>}"
    echo "Target Tracking  : ${POLICY_NAME} (ASGAverageCPUUtilization = ${CPU_TARGET}%)"
    echo "User Data        : ${USERDATA_FILE}"
    echo "Ação             : $([ "$CLEANUP" = "true" ] && echo "CLEANUP" || echo "PROVISIONAR/ATUALIZAR")"
    echo "===================================================================="
    exit 0
fi

if ! command -v aws >/dev/null 2>&1; then
    echo "ERRO: AWS CLI v2 ('aws') não encontrado no PATH." >&2
    exit 1
fi

if [ "$CLEANUP" = "true" ]; then
    echo "==> Removendo Auto Scaling Group '${ASG_NAME}' e Launch Template '${LT_NAME}'..."
    aws autoscaling delete-auto-scaling-group \
        --region "$REGION" \
        --auto-scaling-group-name "$ASG_NAME" \
        --force-delete 2>/dev/null || true
    aws ec2 delete-launch-template \
        --region "$REGION" \
        --launch-template-name "$LT_NAME" 2>/dev/null || true
    echo "==> Limpeza concluída."
    exit 0
fi

USERDATA_B64="$(base64 < "$USERDATA_FILE" | tr -d '\r\n')"
KEY_PART=""
if [ -n "$KEY_NAME" ]; then
    KEY_PART=",\"KeyName\":\"${KEY_NAME}\""
fi

PROFILE_PART=""
if [ -n "$IAM_INSTANCE_PROFILE" ] && [ "$IAM_INSTANCE_PROFILE" != "none" ]; then
    PROFILE_PART=",\"IamInstanceProfile\":{\"Name\":\"${IAM_INSTANCE_PROFILE}\"}"
fi

LT_DATA_JSON="{\"ImageId\":\"${AMI_ID}\",\"InstanceType\":\"${INSTANCE_TYPE}\",\"SecurityGroupIds\":[\"${SG_ID}\"]${KEY_PART}${PROFILE_PART},\"UserData\":\"${USERDATA_B64}\"}"

LT_EXISTS="$(aws ec2 describe-launch-templates \
    --region "$REGION" \
    --launch-template-names "$LT_NAME" \
    --query 'LaunchTemplates[0].LaunchTemplateId' \
    --output text 2>/dev/null || true)"
[ "$LT_EXISTS" = "None" ] && LT_EXISTS=""

if [ -z "$LT_EXISTS" ]; then
    echo "==> Criando Launch Template '${LT_NAME}'..."
    aws ec2 create-launch-template \
        --region "$REGION" \
        --launch-template-name "$LT_NAME" \
        --launch-template-data "$LT_DATA_JSON" >/dev/null
else
    echo "==> Criando nova versão no Launch Template '${LT_NAME}'..."
    aws ec2 create-launch-template-version \
        --region "$REGION" \
        --launch-template-name "$LT_NAME" \
        --launch-template-data "$LT_DATA_JSON" >/dev/null
    echo "==> AVISO: instâncias já em execução só recebem a nova versão do Launch Template após:"
    echo "    aws autoscaling start-instance-refresh --region \"${REGION}\" --auto-scaling-group-name \"${ASG_NAME}\""
fi

ASG_EXISTS="$(aws autoscaling describe-auto-scaling-groups \
    --region "$REGION" \
    --auto-scaling-group-names "$ASG_NAME" \
    --query 'AutoScalingGroups[0].AutoScalingGroupName' \
    --output text 2>/dev/null || true)"
[ "$ASG_EXISTS" = "None" ] && ASG_EXISTS=""

if [ -z "$ASG_EXISTS" ]; then
    echo "==> Criando Auto Scaling Group '${ASG_NAME}'..."
    aws autoscaling create-auto-scaling-group \
        --region "$REGION" \
        --auto-scaling-group-name "$ASG_NAME" \
        --launch-template "LaunchTemplateName=${LT_NAME},Version=\$Latest" \
        --min-size "$MIN_SIZE" \
        --max-size "$MAX_SIZE" \
        --desired-capacity "$DESIRED_CAPACITY" \
        --vpc-zone-identifier "$SUBNET_IDS" \
        --health-check-type EC2 \
        --health-check-grace-period 300
else
    echo "==> Atualizando Auto Scaling Group '${ASG_NAME}'..."
    aws autoscaling update-auto-scaling-group \
        --region "$REGION" \
        --auto-scaling-group-name "$ASG_NAME" \
        --launch-template "LaunchTemplateName=${LT_NAME},Version=\$Latest" \
        --min-size "$MIN_SIZE" \
        --max-size "$MAX_SIZE" \
        --desired-capacity "$DESIRED_CAPACITY" \
        --vpc-zone-identifier "$SUBNET_IDS"
fi

echo "==> Aplicando Target Tracking Policy (${CPU_TARGET}% CPU)..."
POLICY_JSON="{\"TargetValue\":${CPU_TARGET},\"PredefinedMetricSpecification\":{\"PredefinedMetricType\":\"ASGAverageCPUUtilization\"}}"
aws autoscaling put-scaling-policy \
    --region "$REGION" \
    --auto-scaling-group-name "$ASG_NAME" \
    --policy-name "$POLICY_NAME" \
    --policy-type TargetTrackingScaling \
    --target-tracking-configuration "$POLICY_JSON" >/dev/null

echo "==> Auto Scaling Group '${ASG_NAME}' configurado com sucesso!"
