# Auto Scaling e Monitoramento na AWS (CloudWatch & ASG)

> **Projeto:** CaixaNaMão  
> **Sprint:** 4 — Issue #17 (`[Issue 16] Configurar Auto Scaling e monitoramento na AWS`)  
> **Ambiente-alvo:** AWS Academy Sandbox (`t3.micro`, `us-east-1`, `LabRole`)

---

## 1. Visão Geral

Esta entrega adiciona observabilidade centralizada no **Amazon CloudWatch** e automação de **Auto Scaling Group (ASG)** para as instâncias EC2 da plataforma:

| Artefato | Finalidade |
| --- | --- |
| [`scripts/configurar_cloudwatch.sh`](../scripts/configurar_cloudwatch.sh) | Cria Log Groups (retenção 7d), alarmes de CPU/StatusCheck e Dashboard `CaixaNaMao-Observabilidade` |
| [`infra/aws/cloudwatch-agent-config.json`](../infra/aws/cloudwatch-agent-config.json) | Configura o CloudWatch Agent na EC2 para coletar `mem_used_percent`, `swap_used_percent`, disco e logs |
| [`scripts/configurar_autoscaling.sh`](../scripts/configurar_autoscaling.sh) | Cria Launch Template `caixanamao-lt`, ASG `caixanamao-asg` (`min=1`, `desired=1`, `max=2`) e Target Tracking (`CPU=70%`) |
| [`infra/aws/ec2-userdata.sh`](../infra/aws/ec2-userdata.sh) | Bootstrap automático de novas instâncias (Swap 2 GB, Docker Compose v2, clone e `deploy.sh`) |

---

## 2. Provisionamento Passo a Passo

### 2.1 Monitoramento e Logs (CloudWatch)

```bash
# Simulação local sem alterar a AWS
bash scripts/configurar_cloudwatch.sh --instance-id i-0123456789abcdef0 --dry-run

# Provisionamento real
bash scripts/configurar_cloudwatch.sh --instance-id <INSTANCE_ID_EC2> --region us-east-1
```

O dashboard `CaixaNaMao-Observabilidade` monitora:
- `AWS/EC2: CPUUtilization`
- `CaixaNaMao/EC2: mem_used_percent` e `swap_used_percent` (críticos na `t3.micro` com 1 GB RAM + 2 GB Swap — publicados pelo CloudWatch Agent)
- `AWS/EC2: NetworkIn` / `NetworkOut`
- `AWS/EC2: StatusCheckFailed`

#### Instalação manual do CloudWatch Agent numa EC2 já existente
Em instâncias lançadas pelo ASG (`ec2-userdata.sh`), o agente é baixado e iniciado automaticamente. Para habilitar métricas de RAM/Swap e envio de logs numa EC2 criada manualmente (com `LabInstanceProfile` anexado):

```bash
curl -fsSL https://s3.amazonaws.com/amazoncloudwatch-agent/ubuntu/amd64/latest/amazon-cloudwatch-agent.deb -o /tmp/cw-agent.deb
sudo dpkg -i /tmp/cw-agent.deb && rm -f /tmp/cw-agent.deb
sudo /opt/aws/amazon-cloudwatch-agent/bin/amazon-cloudwatch-agent-ctl \
  -a fetch-config -m ec2 -c "file:/home/ubuntu/CaixaNaMao/infra/aws/cloudwatch-agent-config.json" -s
```

> [!NOTE]
> Os alarmes criados por `scripts/configurar_cloudwatch.sh` são vinculados ao `--instance-id` informado. Se o ASG substituir a instância, execute o script novamente com o novo `InstanceId` para atualizar as dimensões dos alarmes.

### 2.2 Auto Scaling Group (`t3.micro`)

```bash
# Simulação local
bash scripts/configurar_autoscaling.sh \
  --ami-id ami-0c7217cdde317cfec \
  --sg-id sg-0123456789abcdef0 \
  --subnet-ids subnet-aaa,subnet-bbb \
  --dry-run

# Provisionamento real (usa --iam-instance-profile LabInstanceProfile por padrão;
# para demonstração stateful sem ALB, recomenda-se --max-size 1)
bash scripts/configurar_autoscaling.sh \
  --ami-id <AMI_UBUNTU_24_04> \
  --sg-id <SECURITY_GROUP_ID> \
  --subnet-ids <SUBNET_1>,<SUBNET_2> \
  --key-name <KEY_PAIR_NAME> \
  --max-size 1
```

> [!TIP]
> Se o laboratório não permitir `LabInstanceProfile`, passe `--iam-instance-profile none`. Caso atualize o `ec2-userdata.sh` e rode o script novamente, aplique a nova versão do Launch Template às instâncias em execução com:
> `aws autoscaling start-instance-refresh --auto-scaling-group-name caixanamao-asg`

### 2.3 Limpeza ao Final da Sessão (`--cleanup`)

```bash
bash scripts/configurar_autoscaling.sh --cleanup
bash scripts/configurar_cloudwatch.sh --cleanup
```

### 2.4 Diagnóstico do Bootstrap (`ec2-userdata.sh`)
Em caso de falha no boot automático de uma instância do ASG, verifique os marcadores `[AVISO][userdata]` e `[ERRO][userdata]` nos logs:
```bash
sudo cat /var/log/caixanamao/userdata-bootstrap.log
cat /var/log/caixanamao/deploy.log
```

---

## 3. Validação sob Carga (Opcional em Sessão AWS)

1. No console AWS, acompanhe **CloudWatch → Dashboards → `CaixaNaMao-Observabilidade`** e **Alarms**.
2. Para exercitar o alarme de CPU e o Target Tracking do ASG (`>= 70%`), gere carga controlada na EC2 (ex.: `stress-ng --cpu 2 --timeout 180s` ou bateria de requisições `/health`).
3. Confira o estado `ALARM` em `caixanamao-ec2-cpu-alta` e o histórico de atividades do ASG `caixanamao-asg`.

---

## 4. Honestidade Técnica e Limitações no AWS Academy Sandbox

1. **Arquitetura Stateful na EC2 única vs. Escala Horizontal Real:**
   No ambiente didático da `t3.micro`, o `docker-compose.yml` executa os containers de aplicação **junto** com PostgreSQL (`postgres` + `postgres-replica`) e Redis na mesma instância. Ao escalar para `2` instâncias via ASG, cada nova EC2 sobe um PostgreSQL/Redis local independente a partir do `ec2-userdata.sh` (sem compartilhar estado com a primeira instância). Em produção real, apenas a camada *stateless* (`servico-pedidos`, `servico-autenticacao`, `servico-estoque`, `frontend-pwa`) fica no ASG atrás de um **Application Load Balancer**, enquanto PostgreSQL (RDS Multi-AZ) e Redis (ElastiCache) ficam centralizados fora do ASG.
2. **Permissões da `LabRole` no AWS Academy:**
   Contas Learner Lab possuem restrições para criação de novas roles IAM customizadas; por isso os scripts operam com `apigatewayv2`, `ec2`, `autoscaling` e `cloudwatch` padrão, enquanto métricas de memória/swap do CloudWatch Agent requerem que a instância possua um Instance Profile com permissão `CloudWatchAgentServerPolicy` (quando permitido pela política do laboratório).
3. **Efemeridade do Sandbox:**
   Todos os recursos são destruídos ao encerrar a sessão do laboratório; os scripts são idempotentes justamente para permitir reprovisionar e limpar (`--cleanup`) em poucos minutos.
