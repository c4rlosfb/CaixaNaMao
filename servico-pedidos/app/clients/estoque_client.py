"""Cliente gRPC para o servico-estoque.

Encapsula o canal gRPC e expõe métodos Python tipados para reserva online e
operações Escrow (cotas locais por terminal — ADR-008 e ADR-009).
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
from collections.abc import Sequence
from dataclasses import dataclass, field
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

GRPC_CHANNEL_OPTIONS: list[tuple[str, object]] = [
    ("grpc.lb_policy_name", "round_robin"),
]


def _montar_target_grpc(host: str, port: int) -> str:
    """Formata o target gRPC com esquema `dns:///` para balanceamento round_robin entre réplicas."""
    host_limpo = host.strip()
    if "://" in host_limpo or host_limpo.startswith(("ipv4:", "ipv6:", "unix:")):
        return host_limpo
    return f"dns:///{host_limpo}:{port}"


class StatusReserva(str, Enum):
    CONFIRMADO = "CONFIRMADO"
    ESTOQUE_INSUFICIENTE = "ESTOQUE_INSUFICIENTE"
    ESTOQUE_BLOQUEADO = "ESTOQUE_BLOQUEADO"
    INDISPONIVEL = "INDISPONIVEL"
    ERRO = "ERRO"


class StatusCota(str, Enum):
    CONFIRMADO = "CONFIRMADO"
    JA_PROCESSADO = "JA_PROCESSADO"
    ESTOQUE_INSUFICIENTE = "ESTOQUE_INSUFICIENTE"
    ESTOQUE_BLOQUEADO = "ESTOQUE_BLOQUEADO"
    COTA_INSUFICIENTE = "COTA_INSUFICIENTE"
    COTA_NAO_ENCONTRADA = "COTA_NAO_ENCONTRADA"
    ITEM_NAO_ENCONTRADO = "ITEM_NAO_ENCONTRADO"
    INVALID_ARGUMENT = "INVALID_ARGUMENT"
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


@dataclass
class CotaTerminalResult:
    item_id: uuid.UUID
    terminal_id: uuid.UUID
    quantidade_alocada: int
    expira_em: str


@dataclass
class AlocarCotaResult:
    sucesso: bool
    status: StatusCota
    mensagem: str
    cotas: list[CotaTerminalResult] = field(default_factory=list)


@dataclass
class ConsumoCotaResult:
    sucesso: bool
    status: StatusCota
    mensagem: str
    ja_processado: bool = False
    cotas: list[CotaTerminalResult] = field(default_factory=list)


@dataclass
class DevolverCotaResult:
    sucesso: bool
    status: StatusCota
    mensagem: str
    cotas: list[CotaTerminalResult] = field(default_factory=list)


@dataclass
class ListarCotasResult:
    sucesso: bool
    cotas: list[CotaTerminalResult] = field(default_factory=list)
    indisponivel: bool = False
    mensagem: str = ""


class StatusReestoque(str, Enum):
    CONFIRMADO = "CONFIRMADO"
    ESTOQUE_BLOQUEADO = "ESTOQUE_BLOQUEADO"
    DESABILITADO = "DESABILITADO"
    INDISPONIVEL = "INDISPONIVEL"
    ERRO = "ERRO"


@dataclass
class ReestocarResult:
    sucesso: bool
    status: StatusReestoque
    mensagem: str
    itens_restaurados: int = 0


def _parse_cotas_proto(cotas_proto) -> list[CotaTerminalResult]:
    return [
        CotaTerminalResult(
            item_id=uuid.UUID(c.item_id),
            terminal_id=uuid.UUID(c.terminal_id),
            quantidade_alocada=int(c.quantidade_alocada),
            expira_em=str(c.expira_em),
        )
        for c in cotas_proto
    ]


def _status_cota_seguro(valor: str) -> StatusCota:
    try:
        return StatusCota(valor)
    except ValueError:
        return StatusCota.ERRO


def _status_cota_de_rpc_error(exc: grpc.aio.AioRpcError) -> StatusCota:
    code = exc.code()
    if code == grpc.StatusCode.NOT_FOUND:
        return StatusCota.ITEM_NAO_ENCONTRADO
    if code == grpc.StatusCode.INVALID_ARGUMENT:
        return StatusCota.INVALID_ARGUMENT
    if code in FALHAS_DE_TRANSPORTE:
        return StatusCota.INDISPONIVEL
    return StatusCota.ERRO


class EstoqueClient:
    """Wrapper sobre o stub gRPC do EstoqueService."""

    def __init__(self, breaker: CircuitBreaker | None = None) -> None:
        self._target = _montar_target_grpc(
            settings.estoque_grpc_host,
            settings.estoque_grpc_port,
        )
        self._channel = grpc.aio.insecure_channel(
            self._target,
            options=GRPC_CHANNEL_OPTIONS,
        )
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
    def target(self) -> str:
        """Target gRPC configurado no canal (ex.: `dns:///servico-estoque:50051`)."""
        return self._target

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
        barraca_id: uuid.UUID | None = None,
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

            req_kwargs: dict[str, object] = {
                "item_id": str(item_id),
                "quantidade": quantidade,
                "pedido_id": str(pedido_id),
                "request_uuid": str(request_uuid),
            }
            if barraca_id is not None:
                req_kwargs["barraca_id"] = str(barraca_id)
            request = estoque_pb2.ReservaRequest(**req_kwargs)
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
        barraca_id: uuid.UUID | None = None,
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

            req_kwargs: dict[str, object] = {
                "item_id": str(item_id),
                "quantidade": quantidade,
                "pedido_id": str(pedido_id),
            }
            if barraca_id is not None:
                req_kwargs["barraca_id"] = str(barraca_id)
            request = estoque_pb2.ReleaseRequest(**req_kwargs)
            metadata = obter_metadados_grpc()
            response = await self._stub.ReleaseReserva(request, timeout=5.0, metadata=metadata)
            self._breaker.registrar_sucesso()
            return ReleaseResult(sucesso=response.sucesso, mensagem=response.mensagem)
        except grpc.aio.AioRpcError as exc:
            self._contabilizar(exc)
            logger.error("gRPC ReleaseReserva falhou: %s", exc)
            return ReleaseResult(sucesso=False, mensagem=str(exc))

    async def consultar_item(
        self,
        item_id: uuid.UUID,
        barraca_id: uuid.UUID | None = None,
    ) -> ItemEstoqueResult | None:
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

            req_kwargs: dict[str, str] = {"item_id": str(item_id)}
            if barraca_id is not None:
                req_kwargs["barraca_id"] = str(barraca_id)
            request = estoque_pb2.ItemRequest(**req_kwargs)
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

    # -----------------------------------------------------------------------
    # Padrão Escrow — Cotas por terminal (ADR-008 / ADR-009 / issue #52)
    # -----------------------------------------------------------------------

    async def alocar_cota_terminal(
        self,
        barraca_id: uuid.UUID,
        terminal_id: uuid.UUID,
        itens: Sequence[tuple[uuid.UUID, int]],
        request_uuid: uuid.UUID,
        ttl_segundos: int = 0,
    ) -> AlocarCotaResult:
        """Transfere quantidade do saldo da barraca para a cota local do terminal."""
        if not self._available or self._stub is None:
            return AlocarCotaResult(
                sucesso=False,
                status=StatusCota.INDISPONIVEL,
                mensagem="Serviço de estoque indisponível (stubs não gerados)",
            )
        if not self._breaker.permite_chamada():
            return AlocarCotaResult(
                sucesso=False,
                status=StatusCota.INDISPONIVEL,
                mensagem="Serviço de estoque indisponível (circuito aberto)",
            )
        contabilizado = False
        try:
            from app.clients import estoque_pb2  # type: ignore[import]

            request = estoque_pb2.AlocarCotaRequest(
                barraca_id=str(barraca_id),
                terminal_id=str(terminal_id),
                itens=[
                    estoque_pb2.ItemQuantidade(item_id=str(item_id), quantidade=qtd)
                    for item_id, qtd in itens
                ],
                request_uuid=str(request_uuid),
                ttl_segundos=ttl_segundos,
            )
            metadata = obter_metadados_grpc()
            response = await self._stub.AlocarCotaTerminal(request, timeout=5.0, metadata=metadata)
            self._breaker.registrar_sucesso()
            contabilizado = True
            return AlocarCotaResult(
                sucesso=response.sucesso,
                status=_status_cota_seguro(response.status),
                mensagem=response.mensagem,
                cotas=_parse_cotas_proto(response.cotas),
            )
        except grpc.aio.AioRpcError as exc:
            self._contabilizar(exc)
            contabilizado = True
            logger.error("gRPC AlocarCotaTerminal falhou: %s", exc)
            return AlocarCotaResult(
                sucesso=False,
                status=_status_cota_de_rpc_error(exc),
                mensagem=exc.details() or str(exc),
            )
        finally:
            if not contabilizado:
                self._breaker.liberar_sonda()

    async def confirmar_consumo_cota(
        self,
        barraca_id: uuid.UUID,
        terminal_id: uuid.UUID,
        itens: Sequence[tuple[uuid.UUID, int]],
        pedido_id: uuid.UUID,
        request_uuid: uuid.UUID,
    ) -> ConsumoCotaResult:
        """Abate da cota do terminal o consumo de uma venda feita offline (idempotente)."""
        if not self._available or self._stub is None:
            return ConsumoCotaResult(
                sucesso=False,
                status=StatusCota.INDISPONIVEL,
                mensagem="Serviço de estoque indisponível (stubs não gerados)",
            )
        if not self._breaker.permite_chamada():
            return ConsumoCotaResult(
                sucesso=False,
                status=StatusCota.INDISPONIVEL,
                mensagem="Serviço de estoque indisponível (circuito aberto)",
            )
        contabilizado = False
        try:
            from app.clients import estoque_pb2  # type: ignore[import]

            request = estoque_pb2.ConfirmarConsumoCotaRequest(
                barraca_id=str(barraca_id),
                terminal_id=str(terminal_id),
                itens=[
                    estoque_pb2.ItemQuantidade(item_id=str(item_id), quantidade=qtd)
                    for item_id, qtd in itens
                ],
                pedido_id=str(pedido_id),
                request_uuid=str(request_uuid),
            )
            metadata = obter_metadados_grpc()
            response = await self._stub.ConfirmarConsumoCota(
                request, timeout=5.0, metadata=metadata
            )
            self._breaker.registrar_sucesso()
            contabilizado = True
            return ConsumoCotaResult(
                sucesso=response.sucesso,
                status=_status_cota_seguro(response.status),
                mensagem=response.mensagem,
                ja_processado=bool(response.ja_processado),
                cotas=_parse_cotas_proto(response.cotas),
            )
        except grpc.aio.AioRpcError as exc:
            self._contabilizar(exc)
            contabilizado = True
            logger.error("gRPC ConfirmarConsumoCota falhou: %s", exc)
            return ConsumoCotaResult(
                sucesso=False,
                status=_status_cota_de_rpc_error(exc),
                mensagem=exc.details() or str(exc),
            )
        finally:
            if not contabilizado:
                self._breaker.liberar_sonda()

    async def devolver_ou_revogar_cota(
        self,
        barraca_id: uuid.UUID,
        terminal_id: uuid.UUID,
        itens: Sequence[tuple[uuid.UUID, int]],
        motivo: str,
        request_uuid: uuid.UUID,
    ) -> DevolverCotaResult:
        """Devolve cota não utilizada ao saldo da barraca (voluntária ou revogação ADMIN)."""
        if not self._available or self._stub is None:
            return DevolverCotaResult(
                sucesso=False,
                status=StatusCota.INDISPONIVEL,
                mensagem="Serviço de estoque indisponível (stubs não gerados)",
            )
        if not self._breaker.permite_chamada():
            return DevolverCotaResult(
                sucesso=False,
                status=StatusCota.INDISPONIVEL,
                mensagem="Serviço de estoque indisponível (circuito aberto)",
            )
        contabilizado = False
        try:
            from app.clients import estoque_pb2  # type: ignore[import]

            request = estoque_pb2.DevolverCotaRequest(
                barraca_id=str(barraca_id),
                terminal_id=str(terminal_id),
                itens=[
                    estoque_pb2.ItemQuantidade(item_id=str(item_id), quantidade=qtd)
                    for item_id, qtd in itens
                ],
                motivo=motivo,
                request_uuid=str(request_uuid),
            )
            metadata = obter_metadados_grpc()
            response = await self._stub.DevolverOuRevogarCota(
                request, timeout=5.0, metadata=metadata
            )
            self._breaker.registrar_sucesso()
            contabilizado = True
            return DevolverCotaResult(
                sucesso=response.sucesso,
                status=_status_cota_seguro(response.status),
                mensagem=response.mensagem,
                cotas=_parse_cotas_proto(response.cotas),
            )
        except grpc.aio.AioRpcError as exc:
            self._contabilizar(exc)
            contabilizado = True
            logger.error("gRPC DevolverOuRevogarCota falhou: %s", exc)
            return DevolverCotaResult(
                sucesso=False,
                status=_status_cota_de_rpc_error(exc),
                mensagem=exc.details() or str(exc),
            )
        finally:
            if not contabilizado:
                self._breaker.liberar_sonda()

    async def listar_cotas_barraca(
        self,
        barraca_id: uuid.UUID,
        terminal_id: uuid.UUID | None = None,
    ) -> ListarCotasResult:
        """Lista as cotas ativas da barraca (opcionalmente filtradas por terminal)."""
        if not self._available or self._stub is None:
            return ListarCotasResult(
                sucesso=False,
                indisponivel=True,
                mensagem="Serviço de estoque indisponível (stubs não gerados)",
            )
        if not self._breaker.permite_chamada():
            return ListarCotasResult(
                sucesso=False,
                indisponivel=True,
                mensagem="Serviço de estoque indisponível (circuito aberto)",
            )
        contabilizado = False
        try:
            from app.clients import estoque_pb2  # type: ignore[import]

            request = estoque_pb2.ListarCotasRequest(
                barraca_id=str(barraca_id),
                terminal_id=str(terminal_id) if terminal_id is not None else "",
            )
            metadata = obter_metadados_grpc()
            response = await self._stub.ListarCotasBarraca(
                request, timeout=5.0, metadata=metadata
            )
            self._breaker.registrar_sucesso()
            contabilizado = True
            return ListarCotasResult(
                sucesso=True,
                cotas=_parse_cotas_proto(response.cotas),
            )
        except grpc.aio.AioRpcError as exc:
            self._contabilizar(exc)
            contabilizado = True
            logger.error("gRPC ListarCotasBarraca falhou: %s", exc)
            return ListarCotasResult(
                sucesso=False,
                indisponivel=exc.code() in FALHAS_DE_TRANSPORTE,
                mensagem=exc.details() or str(exc),
            )
        finally:
            if not contabilizado:
                self._breaker.liberar_sonda()

    async def reestocar(
        self,
        request_uuid: uuid.UUID | None = None,
        barraca_id: uuid.UUID | None = None,
    ) -> ReestocarResult:
        """Aciona o reestoque de demonstração no servico-estoque via gRPC (issue #91)."""
        if not self._available or self._stub is None:
            return ReestocarResult(
                sucesso=False,
                status=StatusReestoque.INDISPONIVEL,
                mensagem="Serviço de estoque indisponível (stubs não gerados)",
            )
        if not self._breaker.permite_chamada():
            return ReestocarResult(
                sucesso=False,
                status=StatusReestoque.INDISPONIVEL,
                mensagem="Serviço de estoque indisponível (circuito aberto)",
            )
        contabilizado = False
        try:
            from app.clients import estoque_pb2  # type: ignore[import]

            request = estoque_pb2.ReestocarRequest(
                request_uuid=str(request_uuid or uuid.uuid4()),
                barraca_id=str(barraca_id) if barraca_id is not None else "",
            )
            metadata = obter_metadados_grpc()
            response = await self._stub.Reestocar(request, timeout=5.0, metadata=metadata)
            self._breaker.registrar_sucesso()
            contabilizado = True
            try:
                status_res = StatusReestoque(response.status)
            except ValueError:
                status_res = StatusReestoque.ERRO
            return ReestocarResult(
                sucesso=bool(response.sucesso),
                status=status_res,
                mensagem=str(response.mensagem),
                itens_restaurados=int(response.itens_restaurados),
            )
        except grpc.aio.AioRpcError as exc:
            self._contabilizar(exc)
            contabilizado = True
            logger.error("gRPC Reestocar falhou: %s", exc)
            status_erro = (
                StatusReestoque.INDISPONIVEL
                if exc.code() in FALHAS_DE_TRANSPORTE
                else StatusReestoque.ERRO
            )
            return ReestocarResult(
                sucesso=False,
                status=status_erro,
                mensagem=exc.details() or str(exc),
            )
        finally:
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
