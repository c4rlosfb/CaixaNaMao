"""Implementação dos RPCs de `EstoqueService` (shared-protos/estoque.proto).

O servicer é fino de propósito: valida entrada, delega para `EstoqueService` e
traduz o resultado de domínio para o contrato gRPC.

Mapeamento de erros (decidido e documentado no PR):

| Situação de domínio             | Resposta gRPC                                   |
|---------------------------------|-------------------------------------------------|
| Reserva confirmada              | `ReservaResponse(sucesso=True, CONFIRMADO)`     |
| Saldo insuficiente              | `ReservaResponse(sucesso=False, ESTOQUE_INSUFICIENTE)` |
| Lock ocupado / Redis fora do ar | `ReservaResponse(sucesso=False, ESTOQUE_BLOQUEADO)` |
| Item inexistente                | `NOT_FOUND` (o contrato não tem status p/ isso) |
| Retry com parâmetros divergentes| `FAILED_PRECONDITION`                           |
| Entrada inválida                | `INVALID_ARGUMENT`                              |
"""

from __future__ import annotations

import logging
import uuid

import grpc
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.clients.event_publisher import EventPublisher
from app.grpc_server.stubs import carregar_stubs
from app.locking.redis_lock import RedisLockManager
from app.services.estoque_service import (
    CotaResumo,
    EstoqueService,
    ResultadoAlocacaoCota,
    ResultadoConsumoCota,
    ResultadoDevolucaoCota,
    ResultadoLiberacao,
    ResultadoReestoque,
    ResultadoReserva,
    StatusAlocacaoCota,
    StatusConsumoCota,
    StatusDevolucaoCota,
    StatusLiberacao,
    StatusReserva,
)
from app.telemetry import get_actor_email, get_actor_id, get_oauth_provider
from app.tenancy import BARRACA_PADRAO_ID

logger = logging.getLogger(__name__)


def _ator_log() -> str:
    ator = get_actor_email() or get_actor_id() or "-"
    provedor = get_oauth_provider()
    return f"{ator} ({provedor})" if provedor else ator


async def _uuid_valido(valor: str, campo: str, context: grpc.aio.ServicerContext) -> uuid.UUID:
    """Converte para UUID ou aborta o RPC com INVALID_ARGUMENT."""
    try:
        return uuid.UUID(str(valor))
    except (ValueError, AttributeError, TypeError):
        await context.abort(
            grpc.StatusCode.INVALID_ARGUMENT,
            f"{campo} deve ser um UUID válido (recebido: {valor!r})",
        )
        raise  # pragma: no cover - abort() sempre levanta


def criar_servicer(
    *,
    session_factory: async_sessionmaker[AsyncSession],
    lock_manager: RedisLockManager,
    publisher: EventPublisher | None = None,
) -> object:
    """Cria o servicer do `EstoqueService`.

    A fábrica (em vez de uma classe de módulo) permite importar este módulo sem
    os stubs gerados — eles só são exigidos no momento da criação.
    """
    estoque_pb2, estoque_pb2_grpc = carregar_stubs()

    class EstoqueServiceServicer(estoque_pb2_grpc.EstoqueServiceServicer):  # type: ignore[misc]
        """Handler dos 8 RPCs de `EstoqueService` (reserva + Escrow multi-tenant + reestoque)."""

        def _serializar_cotas(self, cotas: tuple[CotaResumo, ...]) -> list[object]:
            return [
                estoque_pb2.CotaTerminal(
                    item_id=str(c.item_id),
                    terminal_id=str(c.terminal_id),
                    quantidade_alocada=c.quantidade_alocada,
                    expira_em=c.expira_em_iso,
                )
                for c in cotas
            ]

        async def _parsear_itens_quantidade(
            self, itens_proto, context: grpc.aio.ServicerContext
        ) -> list[tuple[uuid.UUID, int]]:
            itens: list[tuple[uuid.UUID, int]] = []
            for entry in itens_proto:
                item_id = await _uuid_valido(entry.item_id, "item_id", context)
                if entry.quantidade <= 0:
                    await context.abort(
                        grpc.StatusCode.INVALID_ARGUMENT,
                        "quantidade deve ser maior que zero",
                    )
                itens.append((item_id, int(entry.quantidade)))
            return itens

        async def CheckAndReserve(self, request, context):
            item_id = await _uuid_valido(request.item_id, "item_id", context)
            pedido_id = await _uuid_valido(request.pedido_id, "pedido_id", context)
            request_uuid = await _uuid_valido(
                request.request_uuid or str(uuid.uuid4()), "request_uuid", context
            )
            # Contrato: barraca_id vazio = barraca default legada (Sprint 3).
            barraca_id = (
                await _uuid_valido(request.barraca_id, "barraca_id", context)
                if request.barraca_id
                else BARRACA_PADRAO_ID
            )
            if request.quantidade <= 0:
                await context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT, "quantidade deve ser maior que zero"
                )

            async with session_factory() as session:
                servico = EstoqueService(session, lock_manager, publisher)
                resultado: ResultadoReserva = await servico.reservar(
                    item_id=item_id,
                    quantidade=request.quantidade,
                    pedido_id=pedido_id,
                    request_uuid=request_uuid,
                    barraca_id=barraca_id,
                )

            if resultado.status is StatusReserva.ITEM_NAO_ENCONTRADO:
                await context.abort(grpc.StatusCode.NOT_FOUND, resultado.mensagem)
            if resultado.status is StatusReserva.CONFLITO_IDEMPOTENCIA:
                await context.abort(grpc.StatusCode.FAILED_PRECONDITION, resultado.mensagem)
            if resultado.status is StatusReserva.QUANTIDADE_INVALIDA:
                await context.abort(grpc.StatusCode.INVALID_ARGUMENT, resultado.mensagem)

            logger.info(
                "RPC CheckAndReserve: item=%s pedido=%s barraca=%s status=%s ator=%s",
                item_id,
                pedido_id,
                barraca_id,
                resultado.status.value,
                _ator_log(),
            )
            return estoque_pb2.ReservaResponse(
                sucesso=resultado.sucesso,
                status=resultado.status.value,
                mensagem=resultado.mensagem,
            )

        async def ReleaseReserva(self, request, context):
            item_id = await _uuid_valido(request.item_id, "item_id", context)
            pedido_id = await _uuid_valido(request.pedido_id, "pedido_id", context)
            barraca_id = (
                await _uuid_valido(request.barraca_id, "barraca_id", context)
                if request.barraca_id
                else BARRACA_PADRAO_ID
            )
            if request.quantidade <= 0:
                await context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT, "quantidade deve ser maior que zero"
                )

            async with session_factory() as session:
                servico = EstoqueService(session, lock_manager, publisher)
                resultado: ResultadoLiberacao = await servico.liberar(
                    item_id=item_id,
                    quantidade=request.quantidade,
                    pedido_id=pedido_id,
                    request_uuid=uuid.uuid4(),  # token exclusivo por operação (ADR-004)
                    barraca_id=barraca_id,
                )

            if resultado.status is StatusLiberacao.QUANTIDADE_INVALIDA:
                await context.abort(grpc.StatusCode.INVALID_ARGUMENT, resultado.mensagem)

            logger.info(
                "RPC ReleaseReserva: item=%s pedido=%s barraca=%s status=%s ator=%s",
                item_id,
                pedido_id,
                barraca_id,
                resultado.status.value,
                _ator_log(),
            )
            return estoque_pb2.ReleaseResponse(
                sucesso=resultado.sucesso, mensagem=resultado.mensagem
            )

        async def ConsultarItem(self, request, context):
            item_id = await _uuid_valido(request.item_id, "item_id", context)
            barraca_id = (
                await _uuid_valido(request.barraca_id, "barraca_id", context)
                if request.barraca_id
                else BARRACA_PADRAO_ID
            )

            async with session_factory() as session:
                servico = EstoqueService(session, lock_manager, publisher)
                resumo = await servico.consultar(item_id, barraca_id)

            if resumo is None:
                await context.abort(
                    grpc.StatusCode.NOT_FOUND, f"Item {item_id} não encontrado"
                )

            return estoque_pb2.ItemResponse(
                item_id=str(resumo.id),
                nome=resumo.nome,
                quantidade_disponivel=resumo.quantidade_disponivel,
                quantidade_reservada=resumo.quantidade_reservada,
            )

        async def AlocarCotaTerminal(self, request, context):
            barraca_id = await _uuid_valido(request.barraca_id, "barraca_id", context)
            terminal_id = await _uuid_valido(request.terminal_id, "terminal_id", context)
            request_uuid = await _uuid_valido(
                request.request_uuid or str(uuid.uuid4()), "request_uuid", context
            )
            if not request.itens:
                await context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT, "itens não pode ser vazio"
                )
            if request.ttl_segundos < 0:
                await context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT, "ttl_segundos não pode ser negativo"
                )
            itens = await self._parsear_itens_quantidade(request.itens, context)

            async with session_factory() as session:
                servico = EstoqueService(session, lock_manager, publisher)
                resultado: ResultadoAlocacaoCota = await servico.alocar_cota(
                    barraca_id=barraca_id,
                    terminal_id=terminal_id,
                    itens=itens,
                    request_uuid=request_uuid,
                    ttl_segundos=int(request.ttl_segundos),
                )

            if resultado.status is StatusAlocacaoCota.ITEM_NAO_ENCONTRADO:
                await context.abort(grpc.StatusCode.NOT_FOUND, resultado.mensagem)
            if resultado.status is StatusAlocacaoCota.CONFLITO_IDEMPOTENCIA:
                await context.abort(grpc.StatusCode.FAILED_PRECONDITION, resultado.mensagem)
            if resultado.status is StatusAlocacaoCota.ENTRADA_INVALIDA:
                await context.abort(grpc.StatusCode.INVALID_ARGUMENT, resultado.mensagem)

            logger.info(
                "RPC AlocarCotaTerminal: barraca=%s terminal=%s status=%s ator=%s",
                barraca_id,
                terminal_id,
                resultado.status.value,
                _ator_log(),
            )
            return estoque_pb2.AlocarCotaResponse(
                sucesso=resultado.sucesso,
                status=resultado.status.value,
                mensagem=resultado.mensagem,
                cotas=self._serializar_cotas(resultado.cotas),
            )

        async def ConfirmarConsumoCota(self, request, context):
            barraca_id = await _uuid_valido(request.barraca_id, "barraca_id", context)
            terminal_id = await _uuid_valido(request.terminal_id, "terminal_id", context)
            pedido_id = await _uuid_valido(request.pedido_id, "pedido_id", context)
            request_uuid = await _uuid_valido(
                request.request_uuid or str(uuid.uuid4()), "request_uuid", context
            )
            if not request.itens:
                await context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT, "itens não pode ser vazio"
                )
            itens = await self._parsear_itens_quantidade(request.itens, context)

            async with session_factory() as session:
                servico = EstoqueService(session, lock_manager, publisher)
                resultado: ResultadoConsumoCota = await servico.confirmar_consumo_cota(
                    barraca_id=barraca_id,
                    terminal_id=terminal_id,
                    itens=itens,
                    pedido_id=pedido_id,
                    request_uuid=request_uuid,
                )

            if resultado.status is StatusConsumoCota.ITEM_NAO_ENCONTRADO:
                await context.abort(grpc.StatusCode.NOT_FOUND, resultado.mensagem)
            if resultado.status is StatusConsumoCota.CONFLITO_IDEMPOTENCIA:
                await context.abort(grpc.StatusCode.FAILED_PRECONDITION, resultado.mensagem)
            if resultado.status is StatusConsumoCota.ENTRADA_INVALIDA:
                await context.abort(grpc.StatusCode.INVALID_ARGUMENT, resultado.mensagem)

            logger.info(
                "RPC ConfirmarConsumoCota: barraca=%s terminal=%s pedido=%s status=%s ator=%s",
                barraca_id,
                terminal_id,
                pedido_id,
                resultado.status.value,
                _ator_log(),
            )
            return estoque_pb2.ConfirmarConsumoCotaResponse(
                sucesso=resultado.sucesso,
                status=resultado.status.value,
                mensagem=resultado.mensagem,
                ja_processado=resultado.ja_processado,
                cotas=self._serializar_cotas(resultado.cotas),
            )

        async def DevolverOuRevogarCota(self, request, context):
            barraca_id = await _uuid_valido(request.barraca_id, "barraca_id", context)
            terminal_id = await _uuid_valido(request.terminal_id, "terminal_id", context)
            request_uuid = await _uuid_valido(
                request.request_uuid or str(uuid.uuid4()), "request_uuid", context
            )
            itens = await self._parsear_itens_quantidade(request.itens, context)

            async with session_factory() as session:
                servico = EstoqueService(session, lock_manager, publisher)
                resultado: ResultadoDevolucaoCota = await servico.devolver_ou_revogar_cota(
                    barraca_id=barraca_id,
                    terminal_id=terminal_id,
                    itens=itens,
                    motivo=request.motivo,
                    request_uuid=request_uuid,
                )

            if resultado.status is StatusDevolucaoCota.ENTRADA_INVALIDA:
                await context.abort(grpc.StatusCode.INVALID_ARGUMENT, resultado.mensagem)

            logger.info(
                "RPC DevolverOuRevogarCota: barraca=%s terminal=%s motivo=%s status=%s ator=%s",
                barraca_id,
                terminal_id,
                request.motivo,
                resultado.status.value,
                _ator_log(),
            )
            return estoque_pb2.DevolverCotaResponse(
                sucesso=resultado.sucesso,
                status=resultado.status.value,
                mensagem=resultado.mensagem,
                cotas=self._serializar_cotas(resultado.cotas),
            )

        async def ListarCotasBarraca(self, request, context):
            barraca_id = await _uuid_valido(request.barraca_id, "barraca_id", context)
            terminal_id = (
                await _uuid_valido(request.terminal_id, "terminal_id", context)
                if request.terminal_id
                else None
            )

            async with session_factory() as session:
                servico = EstoqueService(session, lock_manager, publisher)
                cotas = await servico.listar_cotas(barraca_id=barraca_id, terminal_id=terminal_id)

            return estoque_pb2.ListarCotasResponse(cotas=self._serializar_cotas(cotas))

        async def Reestocar(self, request, context):
            request_uuid = await _uuid_valido(
                request.request_uuid or str(uuid.uuid4()), "request_uuid", context
            )
            barraca_id = (
                await _uuid_valido(request.barraca_id, "barraca_id", context)
                if request.barraca_id
                else None
            )

            async with session_factory() as session:
                servico = EstoqueService(session, lock_manager, publisher)
                resultado: ResultadoReestoque = await servico.reestocar_demo(
                    request_uuid=request_uuid,
                    barraca_id=barraca_id,
                )

            logger.info(
                "RPC Reestocar: barraca=%s status=%s itens=%d ator=%s",
                barraca_id or "todas",
                resultado.status.value,
                resultado.itens_restaurados,
                _ator_log(),
            )
            return estoque_pb2.ReestocarResponse(
                sucesso=resultado.sucesso,
                status=resultado.status.value,
                mensagem=resultado.mensagem,
                itens_restaurados=resultado.itens_restaurados,
            )

    return EstoqueServiceServicer()
