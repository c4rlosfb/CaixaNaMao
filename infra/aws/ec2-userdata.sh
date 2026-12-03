#!/usr/bin/env bash
# =============================================================================
# User Data de bootstrap para instâncias EC2 provisionadas pelo Auto Scaling.
# Configura Swap de 2 GB (obrigatório na t3.micro), instala Docker Compose v2,
# clona o CaixaNaMão e executa o deploy em modo de homologação.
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

# 3. Clone e subida da stack de homologação
APP_DIR="/home/ubuntu/CaixaNaMao"
if [ ! -d "$APP_DIR" ]; then
    git clone --branch dev https://github.com/c4rlosfb/CaixaNaMao.git "$APP_DIR"
fi
chown -R ubuntu:ubuntu "$APP_DIR"

su - ubuntu -c "cd '$APP_DIR' && bash scripts/deploy.sh >> /var/log/caixanamao/deploy.log 2>&1 || true"
echo "==> [userdata] Bootstrap concluído."
