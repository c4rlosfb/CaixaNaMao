"""Testes E2E de integração SQS (produtores -> SQS -> servico-notificacoes),
paridade do compose de homologação e idempotência de `scripts/configurar_sqs.sh`.
"""

from __future__ import annotations

import contextlib
import importlib
import json
import os
import shutil
import stat
import subprocess
import sys
import uuid
from pathlib import Path
from typing import Any

import pytest
import yaml

from app.channels import HistoricoNotificacoes, StructuredLogChannel
from app.idempotency import InMemoryIdempotencyStore
from app.processor import EventProcessor
from app.sqs_consumer import Boto3SQSAdapter, SQSConsumerWorker

RAIZ_REPO = Path(__file__).resolve().parents[2]


class _FakeBotoSQSBroker:
    """Broker SQS em memória compatível com a interface `boto3.client('sqs')`.

    Permite exercitar produtores reais (`servico-pedidos`, `servico-estoque`) e o
    consumidor real (`Boto3SQSAdapter` + `SQSConsumerWorker`) ponta a ponta com
    `AWS_ENDPOINT_URL=""` e credenciais AWS Academy / IAM Role sem rede externa.
    """

    def __init__(self, filas: list[str]) -> None:
        self.urls: dict[str, str] = {
            nome: f"https://sqs.us-east-1.amazonaws.com/123456789012/{nome}" for nome in filas
        }
        self.mensagens: dict[str, list[dict[str, Any]]] = {url: [] for url in self.urls.values()}
        self.deletadas: list[tuple[str, str]] = []
        self._seq = 0

    def get_queue_url(self, *, QueueName: str) -> dict[str, str]:
        return {"QueueUrl": self.urls[QueueName]}

    def send_message(
        self,
        *,
        QueueUrl: str,
        MessageBody: str,
        MessageAttributes: dict[str, Any] | None = None,
    ) -> dict[str, str]:
        self._seq += 1
        msg_id = f"msg-{self._seq}"
        self.mensagens[QueueUrl].append(
            {
                "MessageId": msg_id,
                "ReceiptHandle": f"rh-{self._seq}",
                "Body": MessageBody,
                "MessageAttributes": MessageAttributes or {},
                "Attributes": {"ApproximateReceiveCount": "1"},
            }
        )
        return {"MessageId": msg_id}

    def receive_message(
        self,
        *,
        QueueUrl: str,
        MaxNumberOfMessages: int = 10,
        WaitTimeSeconds: int = 0,
        VisibilityTimeout: int = 30,
        MessageAttributeNames: list[str] | None = None,
        AttributeNames: list[str] | None = None,
    ) -> dict[str, Any]:
        pendentes = self.mensagens[QueueUrl]
        lote = pendentes[:MaxNumberOfMessages]
        self.mensagens[QueueUrl] = pendentes[MaxNumberOfMessages:]
        return {"Messages": lote}

    def delete_message(self, *, QueueUrl: str, ReceiptHandle: str) -> None:
        self.deletadas.append((QueueUrl, ReceiptHandle))


@contextlib.contextmanager
def _carregar_modulo_de_servico(servico_dir: Path, modulo_nome: str):
    """Importa um módulo de outro serviço sem poluir `sys.modules['app']`."""
    salvos = {
        k: v for k, v in sys.modules.items() if k == "app" or k.startswith("app.")
    }
    for chave in list(salvos):
        sys.modules.pop(chave, None)

    caminho_str = str(servico_dir)
    sys.path.insert(0, caminho_str)
    try:
        modulo = importlib.import_module(modulo_nome)
        yield modulo
    finally:
        if sys.path and sys.path[0] == caminho_str:
            sys.path.pop(0)
        for chave in [k for k in list(sys.modules) if k == "app" or k.startswith("app.")]:
            sys.modules.pop(chave, None)
        sys.modules.update(salvos)


async def test_e2e_pedidos_e_estoque_para_notificacoes_em_aws_real(monkeypatch) -> None:
    """E2E real: servico-pedidos e servico-estoque -> SQS -> servico-notificacoes
    com AWS_ENDPOINT_URL vazio, credenciais AWS Academy (pedidos + consumidor)
    e IAM Role sem chaves 'test' (estoque).
    """
    broker = _FakeBotoSQSBroker(
        ["caixanamao-pedidos-criados", "caixanamao-estoque-atualizado"]
    )
    chamadas_boto: list[tuple[str, dict[str, Any]]] = []

    def _registrar_boto(origem: str):
        def _factory(service: str, **kwargs: Any):
            assert service == "sqs"
            chamadas_boto.append((origem, kwargs))
            return broker

        return _factory

    # 1. Produtor servico-pedidos com AWS_ENDPOINT_URL="" e AWS Academy Session Token
    with _carregar_modulo_de_servico(
        RAIZ_REPO / "servico-pedidos", "app.clients.sqs_client"
    ) as mod_pedidos:
        monkeypatch.setattr(mod_pedidos.boto3, "client", _registrar_boto("servico-pedidos"))
        produtor_pedidos = mod_pedidos.SQSClient(
            region_name="us-east-1",
            endpoint_url="",
            aws_access_key_id="ASIAACADEMY123",
            aws_secret_access_key="SECRETACADEMY123",
            aws_session_token="TOKENACADEMY123",
            queue_name="caixanamao-pedidos-criados",
        )
        pedido_id = uuid.uuid4()
        vendedor_id = uuid.uuid4()
        item_id = uuid.uuid4()
        corr_pedido = str(uuid.uuid4())
        publicado = produtor_pedidos.publish_pedido_criado(
            pedido_id=pedido_id,
            vendedor_id=vendedor_id,
            total="42.50",
            itens=[{"item_id": str(item_id), "quantidade": 2, "preco_unitario": "21.25"}],
            correlation_id=corr_pedido,
            request_id=str(uuid.uuid4()),
        )
        assert publicado is True

    # 2. Produtor servico-estoque com AWS_ENDPOINT_URL="" e delegação IAM Role (sem 'test')
    with _carregar_modulo_de_servico(
        RAIZ_REPO / "servico-estoque", "app.clients.event_publisher"
    ) as mod_estoque:
        import boto3 as boto3_global

        monkeypatch.setattr(boto3_global, "client", _registrar_boto("servico-estoque"))
        produtor_estoque = mod_estoque.SQSEventPublisher(
            queue_name="caixanamao-estoque-atualizado",
            endpoint_url="",
            region_name="us-east-1",
            aws_access_key_id="",
            aws_secret_access_key="",
        )
        corr_estoque = str(uuid.uuid4())
        evento_estoque = mod_estoque.novo_evento_estoque_atualizado(
            tipo_movimentacao="RESERVA",
            item_id=item_id,
            pedido_id=pedido_id,
            quantidade=2,
            quantidade_disponivel=1,
            quantidade_reservada=2,
            correlation_id=corr_estoque,
        )
        await produtor_estoque.publicar_estoque_atualizado(evento=evento_estoque)
        await produtor_estoque.aguardar_publicacoes()

    # 3. Consumidor servico-notificacoes com AWS_ENDPOINT_URL="" e AWS Academy Session Token
    monkeypatch.setattr("app.sqs_consumer.boto3.client", _registrar_boto("servico-notificacoes"))
    adapter = Boto3SQSAdapter(
        region_name="us-east-1",
        endpoint_url="",
        aws_access_key_id="ASIAACADEMY123",
        aws_secret_access_key="SECRETACADEMY123",
        aws_session_token="TOKENACADEMY123",
        wait_time_seconds=0,
    )
    historico = HistoricoNotificacoes()
    processor = EventProcessor(
        idempotency=InMemoryIdempotencyStore(),
        channels=[StructuredLogChannel(historico)],
        limiar_estoque_baixo=3,
    )
    worker = SQSConsumerWorker(
        adapter=adapter,
        processor=processor,
        queues=["caixanamao-pedidos-criados", "caixanamao-estoque-atualizado"],
        wait_time_seconds=0,
    )

    n_pedidos = await worker.consumir_ciclo("caixanamao-pedidos-criados")
    n_estoque = await worker.consumir_ciclo("caixanamao-estoque-atualizado")

    assert n_pedidos == 1
    assert n_estoque == 1
    assert len(broker.deletadas) == 2

    # Verifica credenciais usadas por cada serviço (zero endpoint_url local, zero chaves 'test')
    por_origem = dict(chamadas_boto)
    for origem in ("servico-pedidos", "servico-estoque", "servico-notificacoes"):
        assert "endpoint_url" not in por_origem[origem]
        assert por_origem[origem]["region_name"] == "us-east-1"

    assert por_origem["servico-pedidos"]["aws_session_token"] == "TOKENACADEMY123"
    assert por_origem["servico-notificacoes"]["aws_session_token"] == "TOKENACADEMY123"
    assert "aws_access_key_id" not in por_origem["servico-estoque"]
    assert "aws_secret_access_key" not in por_origem["servico-estoque"]

    # Verifica notificações reais geradas e correlação preservada
    notifs = historico.listar(limit=10)
    assert len(notifs) == 2
    por_tipo = {n.tipo.value: n for n in notifs}
    assert "CONFIRMACAO_PEDIDO" in por_tipo
    assert "ALERTA_ESTOQUE_BAIXO" in por_tipo
    assert por_tipo["CONFIRMACAO_PEDIDO"].correlation_id == corr_pedido
    assert por_tipo["CONFIRMACAO_PEDIDO"].detalhes["pedido_id"] == str(pedido_id)
    assert por_tipo["ALERTA_ESTOQUE_BAIXO"].correlation_id == corr_estoque
    assert por_tipo["ALERTA_ESTOQUE_BAIXO"].detalhes["item_id"] == str(item_id)


def test_compose_homolog_alinha_produtores_e_consumidor_para_aws_sqs_real() -> None:
    """Produtores e consumidor precisam compartilhar a mesma config SQS em homologação."""

    class _ComposeLoader(yaml.SafeLoader):
        pass

    _ComposeLoader.add_constructor(
        "!override",
        lambda loader, node: (
            loader.construct_sequence(node)
            if isinstance(node, yaml.SequenceNode)
            else loader.construct_mapping(node)
        ),
    )

    base = yaml.load((RAIZ_REPO / "docker-compose.yml").read_text(encoding="utf-8"), Loader=_ComposeLoader)
    homolog = yaml.load(
        (RAIZ_REPO / "docker-compose.homolog.yml").read_text(encoding="utf-8"),
        Loader=_ComposeLoader,
    )

    assert homolog["services"]["localstack"]["profiles"] == ["localstack"]

    for servico in ("servico-pedidos", "servico-estoque", "servico-notificacoes"):
        env_base = base["services"][servico]["environment"]
        assert "AWS_ENDPOINT_URL" in env_base
        assert env_base["AWS_ENDPOINT_URL"] == "${AWS_ENDPOINT_URL:-http://localstack:4566}"
        assert "AWS_SESSION_TOKEN" in env_base

        env_homolog = homolog["services"][servico]["environment"]
        assert env_homolog["AWS_ENDPOINT_URL"] == "${SQS_HOMOLOG_ENDPOINT_URL:-}"
        assert env_homolog["AWS_ACCESS_KEY_ID"] == "${AWS_ACCESS_KEY_ID:-}"
        assert env_homolog["AWS_SECRET_ACCESS_KEY"] == "${AWS_SECRET_ACCESS_KEY:-}"
        assert env_homolog["AWS_SESSION_TOKEN"] == "${AWS_SESSION_TOKEN:-}"


def _localizar_bash() -> str | None:
    candidatos = [
        r"C:\Program Files\Git\bin\bash.exe",
        shutil.which("bash"),
    ]
    for cand in candidatos:
        if cand and Path(cand).is_file():
            return cand
    return None


def test_configurar_sqs_script_cria_e_atualiza_filas_idempotentemente(tmp_path: Path) -> None:
    """Valida `scripts/configurar_sqs.sh` com AWS CLI fake stateful (create vs set-attributes)."""
    bash = _localizar_bash()
    if not bash:
        pytest.skip("bash indisponível no ambiente de teste")

    estado_path = tmp_path / "sqs_state.json"
    log_path = tmp_path / "aws_calls.jsonl"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()

    fake_aws_py = bin_dir / "fake_aws.py"
    fake_aws_py.write_text(
        """import json, os, sys
from pathlib import Path

state_file = Path(os.environ["FAKE_SQS_STATE"])
log_file = Path(os.environ["FAKE_SQS_LOG"])
state = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}

args = sys.argv[1:]
# Remove --region <r> e --endpoint-url <u?>
i = 0
region = "us-east-1"
while i < len(args):
    if args[i] == "--region":
        region = args[i + 1]
        i += 2
    elif args[i] == "--endpoint-url":
        i += 2
    elif args[i] == "sqs":
        i += 1
        break
    else:
        i += 1

cmd = args[i]
rest = args[i + 1:]
opts = {}
j = 0
while j < len(rest):
    if rest[j].startswith("--"):
        opts[rest[j]] = rest[j + 1] if j + 1 < len(rest) else ""
        j += 2
    else:
        j += 1

with log_file.open("a", encoding="utf-8") as fp:
    fp.write(json.dumps({"cmd": cmd, "opts": opts}) + "\\n")

if cmd == "get-queue-url":
    name = opts["--queue-name"]
    if name not in state:
        sys.stderr.write("NonExistentQueue\\n")
        sys.exit(254)
    print(state[name]["url"])
elif cmd == "create-queue":
    name = opts["--queue-name"]
    attrs = json.loads(opts.get("--attributes", "{}"))
    url = f"https://sqs.{region}.amazonaws.com/123456789012/{name}"
    arn = f"arn:aws:sqs:{region}:123456789012:{name}"
    state[name] = {"url": url, "arn": arn, "attributes": attrs}
    state_file.write_text(json.dumps(state), encoding="utf-8")
    print(url)
elif cmd == "get-queue-attributes":
    url = opts["--queue-url"]
    found = next(v for v in state.values() if v["url"] == url)
    print(found["arn"])
elif cmd == "set-queue-attributes":
    url = opts["--queue-url"]
    attrs = json.loads(opts.get("--attributes", "{}"))
    for v in state.values():
        if v["url"] == url:
            v["attributes"].update(attrs)
    state_file.write_text(json.dumps(state), encoding="utf-8")
else:
    sys.stderr.write(f"Comando desconhecido: {cmd}\\n")
    sys.exit(2)
""",
        encoding="utf-8",
    )

    aws_shim = bin_dir / "aws"
    py_posix = sys.executable.replace("\\", "/")
    fake_py_posix = str(fake_aws_py).replace("\\", "/")
    aws_shim.write_text(
        f'#!/usr/bin/env bash\nexec "{py_posix}" "{fake_py_posix}" "$@"\n',
        encoding="utf-8",
    )
    aws_shim.chmod(aws_shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    env = os.environ.copy()
    env["FAKE_SQS_STATE"] = str(estado_path)
    env["FAKE_SQS_LOG"] = str(log_path)
    # Converte bin_dir para estilo POSIX quando rodando sob Git Bash no Windows
    bin_dir_env = str(bin_dir)
    if os.name == "nt" and len(bin_dir_env) >= 2 and bin_dir_env[1] == ":":
        drive = bin_dir_env[0].lower()
        bin_dir_posix = f"/{drive}" + bin_dir_env[2:].replace("\\", "/")
        env["PATH"] = f"{bin_dir_posix}:{env.get('PATH', '')}"
    else:
        env["PATH"] = f"{bin_dir_env}{os.pathsep}{env.get('PATH', '')}"

    script_path = str(RAIZ_REPO / "scripts" / "configurar_sqs.sh")

    # 1ª execução: filas ainda não existem -> create-queue (2 DLQs + 2 filas principais)
    r1 = subprocess.run(
        [bash, script_path, "--region", "us-east-1"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r1.returncode == 0, f"stdout={r1.stdout}\nstderr={r1.stderr}"
    calls_1 = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert sum(1 for c in calls_1 if c["cmd"] == "create-queue") == 4
    assert sum(1 for c in calls_1 if c["cmd"] == "set-queue-attributes") == 0

    estado = json.loads(estado_path.read_text(encoding="utf-8"))
    for fila in ("caixanamao-pedidos-criados", "caixanamao-estoque-atualizado"):
        attrs = estado[fila]["attributes"]
        assert attrs["MessageRetentionPeriod"] == "345600"
        redrive = json.loads(attrs["RedrivePolicy"])
        assert redrive["deadLetterTargetArn"] == f"arn:aws:sqs:us-east-1:123456789012:{fila}-dlq"
        assert redrive["maxReceiveCount"] == "3"

    # 2ª execução: filas já existem -> get-queue-url + set-queue-attributes (0 create-queue)
    log_path.unlink()
    r2 = subprocess.run(
        [bash, script_path, "--region", "us-east-1"],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert r2.returncode == 0, f"stdout={r2.stdout}\nstderr={r2.stderr}"
    calls_2 = [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]
    assert sum(1 for c in calls_2 if c["cmd"] == "create-queue") == 0
    assert sum(1 for c in calls_2 if c["cmd"] == "get-queue-url") == 4
    assert sum(1 for c in calls_2 if c["cmd"] == "set-queue-attributes") == 4
