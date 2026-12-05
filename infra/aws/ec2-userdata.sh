#!/usr/bin/env bash
# =============================================================================
# User Data de bootstrap para instâncias EC2 provisionadas pelo Auto Scaling.
# Configura Swap de 2 GB (obrigatório na t3.micro), instala Docker Compose v2,
# clona o CaixaNaMão, inicia o CloudWatch Agent e executa o deploy.
# =============================================================================
set -euo pipefail

mkdir -p /var/log/caixanamao
exec > >(tee -a /var/log/caixanamao/userdata-bootstrap.log) 2>&1

echo "==> [userdata] Iniciando bootstrap CaixaNaMao..."

# 1. Swap de 2 GB obrigatório na t3.micro (evita OOM Killer)
if [ ! -f /swapfile ]; then
    fallocate -l 2G /swapfile
    chmod 600 /swapfile
    mkswap /swapfile
    swapon /swapfile
    if ! grep -q '^/swapfile ' /etc/fstab; then
        echo '/swapfile none swap sw 0 0' >> /etc/fstab
    fi
fi

# 2. Dependências de runtime
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y docker.io docker-compose-v2 git curl
usermod -aG docker ubuntu || true
systemctl enable --now docker

# 3. Clone do repositório
APP_DIR="/home/ubuntu/CaixaNaMao"
if [ ! -d "$APP_DIR" ]; then
    git clone --branch dev https://github.com/c4rlosfb/CaixaNaMao.git "$APP_DIR"
fi
chown -R ubuntu:ubuntu "$APP_DIR"

# 4. Instalação e inicialização do Amazon CloudWatch Agent (métricas RAM/Swap + logs)
CW_CONFIG="${APP_DIR}/infra/aws/cloudwatch-agent-config.json"
if [ ! -x /opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl ]; then
    echo "==> [userdata] Baixando e instalando amazon-cloudwatch-agent..."
    if curl -fsSL "https://s3.amazonaws.com/amazoncloudwatch-agent/ubuntu/amd64/latest/amazon-cloudwatch-agent.deb" -o /tmp/cw-agent.deb; then
        dpkg -i /tmp/cw-agent.deb || echo "[AVISO][userdata] Falha ao instalar amazon-cloudwatch-agent.deb (continuando bootstrap)" >&2
        rm -f /tmp/cw-agent.deb
    else
        echo "[AVISO][userdata] Falha ao baixar amazon-cloudwatch-agent.deb" >&2
    fi
fi

if [ -x /opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl ] && [ -f "$CW_CONFIG" ]; then
    if ! /opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl \
        -a fetch-config -m ec2 -c "file:${CW_CONFIG}" -s; then
        echo "[AVISO][userdata] Falha ao iniciar CloudWatch Agent (verifique IamInstanceProfile/LabInstanceProfile)." >&2
    fi
fi

# 5. Subida da stack de homologação (registra erro explícito se falhar)
chown -R ubuntu:ubuntu /var/log/caixanamao
if ! su - ubuntu -c "cd '$APP_DIR' && bash scripts/deploy.sh >> /var/log/caixanamao/deploy.log 2>&1"; then
    echo "[ERRO][userdata] Falha ao executar scripts/deploy.sh — verifique /var/log/caixanamao/deploy.log" >&2
fi

echo "==> [userdata] Bootstrap concluído."
