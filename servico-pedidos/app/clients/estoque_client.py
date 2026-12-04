"""Cliente gRPC para o servico-estoque.

Encapsula o canal gRPC e expõe métodos Python tipados.
O canal é criado uma única vez (singleton) e reutilizado entre requests.

Nota: os stubs (estoque_pb2, estoque_pb2_grpc) são gerados em build time pelo
Dockerfile do serviço (contexto de build = raiz do repositório). Para gerar
localmente, a partir da raiz do repositório:

    python -m grpc_tools.protoc -I shared-protos \
        --python_out=servico-pedidos/app/clients \
        --grpc_python_out=servico-pedidos/app/clients \
        shared-protos/estoque.proto
    sed -i 's|^import estoque_pb2 as estoque__pb2$|from app.clients import estoque_pb2 as estoque__pb2|' \
        servico-pedidos/app/clients/estoque_pb2_grpc.py

O `sed` é obrigatório: o protoc gera `import estoque_pb2` (absoluto) no
`*_pb2_grpc.py`, e esse import não resolve quando o módulo é carregado como
`app.clients.estoque_pb2_grpc` — sem ele o cliente cai em `disponivel == False`.

Os arquivos gerados (*_pb2.py) estão no .gitignore — nunca versionados.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from enum import Enum

import grpc

from app.clients.circuit_breaker import CircuitBreaker
from app.config import settings
from app.telemetry import obter_metadados_grpc

logger = logging.getLogger(__name__)

# Códigos que significam "o caminho até o servico-estoque está quebrado"; os demais
# (ex.: NOT_FOUND) são resposta do servidor e não contam como falha do circuito.
FALHAS_DE_TRANSPORTE = frozenset(
    {grpc.StatusCode.UNAVAILABLE, grpc.StatusCode.DEADLINE_EXCEEDED}
)


class StatusReserva(str, Enum):
    CONFIRMADO = "CONFIRMADO"
    ESTOQUE_INSUFICIENTE = "ESTOQUE_INSUFICIENTE"
    ESTOQUE_BLOQUEADO = "ESTOQUE_BLOQUEADO"
    INDISPONIVEL = "INDISPONIVEL"
    ERRO = "ERRO"


@dataclass
class ReservaResult:
    sucesso: bool
    status: StatusReserva
    mensagem: str


@dataclass
class ReleaseResult:
    sucesso: bool
    mensagem: str


@dataclass
class ItemEstoqueResult:
    item_id: uuid.UUID
    nome: str
    quantidade_disponivel: int
    quantidade_reservada: int


class EstoqueClient:
    """Wrapper sobre o stub gRPC do EstoqueService."""

    def __init__(self, breaker: CircuitBreaker | None = None) -> None:
        target = f"{settings.estoque_grpc_host}:{settings.estoque_grpc_port}"
        self._channel = grpc.aio.insecure_channel(target)
        # Um circuito por destino: falha de transporte em qualquer RPC conta para
        # o mesmo servico-estoque (issue #16).
        self._breaker = breaker or CircuitBreaker(
            "estoque",
            falhas_limite=settings.circuit_breaker_falhas_limite,
            reset_segundos=settings.circuit_breaker_reset_segundos,
        )
        # Import tardio: stubs só existem após geração via protoc
        try:
            from app.clients import estoque_pb2_grpc  # type: ignore[import]
            self._stub = estoque_pb2_grpc.EstoqueServiceStub(self._channel)
            self._available = True
        except ImportError:
            logger.warning(
                "Stubs gRPC não encontrados. Gere-os conforme o comando no docstring "
                "deste módulo (ou use a imagem Docker do serviço). Em testes, use "
                "MockEstoqueClient."
            )
            self._stub = None
            self._available = False

    @property
    def disponivel(self) -> bool:
        """True quando os stubs do contrato foram carregados (canal pronto para uso)."""
        return self._available

    @property
    def circuito(self) -> CircuitBreaker:
        """Estado do Circuit Breaker (observabilidade e testes)."""
        return self._breaker

    def _contabilizar(self, exc: grpc.aio.AioRpcError) -> None:
        """Falha de transporte abre o circuito; resposta de erro do servidor não."""
        if exc.code() in FALHAS_DE_TRANSPORTE:
            self._breaker.registrar_falha()
        else:
            self._breaker.registrar_sucesso()

    async def check_and_reserve(
        self,
        item_id: uuid.UUID,
        quantidade: int,
        pedido_id: uuid.UUID,
        request_uuid: uuid.UUID,
    ) -> ReservaResult:
        if not self._available or self._stub is None:
            return ReservaResult(
                sucesso=False,
                status=StatusReserva.ESTOQUE_BLOQUEADO,
                mensagem="Serviço de estoque indisponível (stubs não gerados)",
            )
        if not self._breaker.permite_chamada():
            return ReservaResult(
                sucesso=False,
                status=StatusReserva.INDISPONIVEL,
                mensagem="Serviço de estoque indisponível (circuito aberto)",
            )
        contabilizado = False
        try:
            from app.clients import estoque_pb2  # type: ignore[import]

            request = estoque_pb2.ReservaRequest(
                item_id=str(item_id),
                quantidade=quantidade,
                pedido_id=str(pedido_id),
                request_uuid=str(request_uuid),
            )
            metadata = obter_metadados_grpc()
            response = await self._stub.CheckAndReserve(request, timeout=5.0, metadata=metadata)
            self._breaker.registrar_sucesso()
            contabilizado = True
            return ReservaResult(
                sucesso=response.sucesso,
                status=StatusReserva(response.status),
                mensagem=response.mensagem,
            )
        except grpc.aio.AioRpcError as exc:
            self._contabilizar(exc)
            contabilizado = True
            logger.error("gRPC CheckAndReserve falhou: %s", exc)
            return ReservaResult(
                sucesso=False,
                status=StatusReserva.ERRO,
                mensagem=str(exc),
            )
        finally:
            # Garante liberação da vaga de sondagem inclusive em BaseException (ex.: asyncio.CancelledError).
            if not contabilizado:
                self._breaker.liberar_sonda()

    async def release_reserva(
        self,
        item_id: uuid.UUID,
        quantidade: int,
        pedido_id: uuid.UUID,
    ) -> ReleaseResult:
        """Libera reserva de estoque (compensação / cancelamento).

        Intencionalmente **não** consulta `permite_chamada()` do Circuit Breaker:
        quando o circuito abre no meio de um pedido multi-item, bloquear a
        compensação deixaria reservas órfãs para um pedido inexistente. O desfecho
        da chamada continua alimentando o estado do circuito.
        """
        if not self._available or self._stub is None:
            return ReleaseResult(sucesso=False, mensagem="Serviço de estoque indisponível")
        try:
            from app.clients import estoque_pb2  # type: ignore[import]

            request = estoque_pb2.ReleaseRequest(
                item_id=str(item_id),
                quantidade=quantidade,
                pedido_id=str(pedido_id),
            )
            metadata = obter_metadados_grpc()
            response = await self._stub.ReleaseReserva(request, timeout=5.0, metadata=metadata)
            self._breaker.registrar_sucesso()
            return ReleaseResult(sucesso=response.sucesso, mensagem=response.mensagem)
        except grpc.aio.AioRpcError as exc:
            self._contabilizar(exc)
            logger.error("gRPC ReleaseReserva falhou: %s", exc)
            return ReleaseResult(sucesso=False, mensagem=str(exc))

    async def consultar_item(self, item_id: uuid.UUID) -> ItemEstoqueResult | None:
        """Consulta os dados e saldo atual de um item no servico-estoque via gRPC."""
        if not self._available or self._stub is None:
            logger.warning("Serviço de estoque indisponível para consulta de item %s", item_id)
            return None
        if not self._breaker.permite_chamada():
            logger.warning("Circuito aberto: consulta do item %s não foi enviada", item_id)
            return None
        contabilizado = False
        try:
            from app.clients import estoque_pb2  # type: ignore[import]

            request = estoque_pb2.ItemRequest(item_id=str(item_id))
            metadata = obter_metadados_grpc()
            response = await self._stub.ConsultarItem(request, timeout=5.0, metadata=metadata)
            self._breaker.registrar_sucesso()
            contabilizado = True
            return ItemEstoqueResult(
                item_id=uuid.UUID(response.item_id),
                nome=response.nome,
                quantidade_disponivel=response.quantidade_disponivel,
                quantidade_reservada=response.quantidade_reservada,
            )
        except grpc.aio.AioRpcError as exc:
            self._contabilizar(exc)
            contabilizado = True
            if exc.code() == grpc.StatusCode.NOT_FOUND:
                logger.info("Item %s não encontrado no estoque", item_id)
                return None
            logger.error("gRPC ConsultarItem falhou para o item %s: %s", item_id, exc)
            return None
        except Exception as exc:
            logger.error("Erro inesperado ao consultar item %s: %s", item_id, exc)
            return None
        finally:
            # Garante liberação da vaga de sondagem inclusive em BaseException (ex.: asyncio.CancelledError).
            if not contabilizado:
                self._breaker.liberar_sonda()

    async def close(self) -> None:
        await self._channel.close()


# Instância singleton — inicializada no lifespan da aplicação
_estoque_client: EstoqueClient | None = None


def get_estoque_client() -> EstoqueClient:
    global _estoque_client
    if _estoque_client is None:
        _estoque_client = EstoqueClient()
    return _estoque_client
