"""Serviço de domínio do estoque: reserva, liberação e consulta.

Fluxo de reserva implementado exatamente como especificado em
`docs/arquitetura.md` §3.3 e no ADR-004:

1. checagem de idempotência no ledger (`movimentacoes`), por par (pedido, item);
2. aquisição do lock distribuído `SET lock:estoque:{item_id} {request_uuid} NX EX 5`
   (falha do Redis ⇒ **fail closed** ⇒ `ESTOQUE_BLOQUEADO`);
3. transação PostgreSQL com **UPDATE condicional atômico**
   (`WHERE quantidade_disponivel >= :quantidade`) + linha em `movimentacoes`,
   com o lease do lock renovado por um watchdog a cada 1/3 do TTL;
4. reconferência de posse do lock imediatamente antes do `COMMIT` — se o lease
   foi perdido, a transação é descartada (`ESTOQUE_BLOQUEADO`);
5. liberação do lock via Lua com checagem de propriedade;
6. publicação best-effort do evento `EstoqueAtualizado`.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from enum import Enum

from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.event_publisher import EventPublisher, NullEventPublisher, novo_evento_estoque_atualizado
from app.locking.redis_lock import LockIndisponivelError, RedisLockManager
from app.models.enums import TipoMovimentacao
from app.models.item import Item
from app.repositories.estoque_repository import EstoqueRepository
from app.telemetry import get_correlation_id, get_request_id
from app.tenancy import BARRACA_PADRAO_ID

logger = logging.getLogger(__name__)


class StatusReserva(str, Enum):
    """Resultado de uma reserva.

    `CONFIRMADO`, `ESTOQUE_INSUFICIENTE` e `ESTOQUE_BLOQUEADO` são exatamente os
    valores do contrato gRPC. `ITEM_NAO_ENCONTRADO`, `CONFLITO_IDEMPOTENCIA` e
    `QUANTIDADE_INVALIDA` são internos: o contrato não tem campo para expressá-los,
    então o servicer os traduz para os status gRPC `NOT_FOUND`,
    `FAILED_PRECONDITION` e `INVALID_ARGUMENT`.
    """

    CONFIRMADO = "CONFIRMADO"
    ESTOQUE_INSUFICIENTE = "ESTOQUE_INSUFICIENTE"
    ESTOQUE_BLOQUEADO = "ESTOQUE_BLOQUEADO"
    ITEM_NAO_ENCONTRADO = "ITEM_NAO_ENCONTRADO"
    CONFLITO_IDEMPOTENCIA = "CONFLITO_IDEMPOTENCIA"
    QUANTIDADE_INVALIDA = "QUANTIDADE_INVALIDA"


class StatusLiberacao(str, Enum):
    """Resultado de uma liberação (o contrato só expõe `sucesso` + `mensagem`)."""

    APLICADA = "APLICADA"
    JA_APLICADA = "JA_APLICADA"
    RESERVA_NAO_ENCONTRADA = "RESERVA_NAO_ENCONTRADA"
    PARAMETROS_DIVERGENTES = "PARAMETROS_DIVERGENTES"
    ESTOQUE_BLOQUEADO = "ESTOQUE_BLOQUEADO"
    INCONSISTENCIA = "INCONSISTENCIA"
    QUANTIDADE_INVALIDA = "QUANTIDADE_INVALIDA"


def quantidade_valida(quantidade: object) -> bool:
    """Quantidade precisa ser inteiro maior que zero.

    Validação na camada de domínio (e não só no servicer): uma quantidade
    negativa passaria pelo `UPDATE ... WHERE quantidade_disponivel >= :q` e
    *aumentaria* o saldo — corrompendo o estoque. Vale para qualquer chamador
    futuro, não apenas para o caminho gRPC.
    """
    return isinstance(quantidade, int) and not isinstance(quantidade, bool) and quantidade > 0


@dataclass(frozen=True)
class ItemResumo:
    """Projeção imutável de um item (usada nas respostas gRPC)."""

    id: uuid.UUID
    nome: str
    quantidade_disponivel: int
    quantidade_reservada: int

    @classmethod
    def de_item(cls, item: Item) -> ItemResumo:
        return cls(
            id=item.id,
            nome=item.nome,
            quantidade_disponivel=item.quantidade_disponivel,
            quantidade_reservada=item.quantidade_reservada,
        )


@dataclass(frozen=True)
class ResultadoReserva:
    status: StatusReserva
    mensagem: str
    item: ItemResumo | None = None

    @property
    def sucesso(self) -> bool:
        return self.status is StatusReserva.CONFIRMADO


@dataclass(frozen=True)
class ResultadoLiberacao:
    status: StatusLiberacao
    mensagem: str
    item: ItemResumo | None = None

    @property
    def sucesso(self) -> bool:
        return self.status in (StatusLiberacao.APLICADA, StatusLiberacao.JA_APLICADA)


class EstoqueService:
    """Orquestra lock + transação + ledger para uma unidade de trabalho."""

    def __init__(
        self,
        session: AsyncSession,
        lock_manager: RedisLockManager,
        publisher: EventPublisher | None = None,
    ) -> None:
        self._session = session
        self._lock = lock_manager
        self._publisher: EventPublisher = publisher or NullEventPublisher()
        self._repo = EstoqueRepository(session)

    # ------------------------------------------------------------------
    # Reserva
    # ------------------------------------------------------------------
    async def reservar(
        self,
        *,
        item_id: uuid.UUID,
        quantidade: int,
        pedido_id: uuid.UUID,
        request_uuid: uuid.UUID,
        barraca_id: uuid.UUID = BARRACA_PADRAO_ID,
    ) -> ResultadoReserva:
        # 0. Entrada inválida nunca chega ao banco (quantidade negativa aumentaria o saldo).
        if not quantidade_valida(quantidade):
            logger.warning("Reserva recusada: quantidade inválida (%r)", quantidade)
            return ResultadoReserva(
                StatusReserva.QUANTIDADE_INVALIDA,
                f"quantidade deve ser um inteiro maior que zero (recebido: {quantidade!r})",
            )

        # 1. Idempotência por ITEM: retry do mesmo pedido/item não reserva duas
        #    vezes. O pedido pode ter vários itens (um CheckAndReserve por item).
        reserva_existente = await self._repo.buscar_movimentacao(
            pedido_id, TipoMovimentacao.RESERVA, item_id, barraca_id
        )
        if reserva_existente is not None:
            if reserva_existente.quantidade != quantidade:
                logger.warning(
                    "Retry do pedido %s para o item %s com quantidade divergente da reserva",
                    pedido_id,
                    item_id,
                )
                return ResultadoReserva(
                    StatusReserva.CONFLITO_IDEMPOTENCIA,
                    "Item já reservado neste pedido com quantidade diferente",
                )
            item = await self._repo.buscar_item(item_id, barraca_id)
            logger.info("Reserva idempotente (pedido %s, item %s já reservado)", pedido_id, item_id)
            return ResultadoReserva(
                StatusReserva.CONFIRMADO,
                "Reserva já registrada para este item do pedido (idempotente)",
                ItemResumo.de_item(item) if item else None,
            )

        # 2. Lock distribuído — fail closed quando o Redis não responde.
        try:
            adquirido = await self._lock.adquirir(item_id, request_uuid)
        except LockIndisponivelError as exc:
            logger.error("Reserva recusada: %s", exc)
            return ResultadoReserva(
                StatusReserva.ESTOQUE_BLOQUEADO,
                "Serviço de locking indisponível; reserva recusada (fail closed)",
            )
        if not adquirido:
            logger.info("Item %s já está bloqueado por outra requisição", item_id)
            return ResultadoReserva(
                StatusReserva.ESTOQUE_BLOQUEADO,
                "Item bloqueado por outra operação; tente novamente",
            )

        # 3. Transação atômica, com o lease do lock renovado enquanto o bloco roda:
        #    uma transação mais longa que o TTL não deixa o lock expirar no meio.
        #    `precisa_liberar_lock` evita um EVAL inútil (e um warning enganoso)
        #    quando já sabemos que o lease se perdeu nesta operação.
        precisa_liberar_lock = True
        try:
            async with self._lock.manter_vivo(item_id, request_uuid):
                item = await self._repo.reservar_atomico(item_id, quantidade, barraca_id)
                if item is None:
                    await self._session.rollback()
                    if await self._repo.buscar_item(item_id, barraca_id) is None:
                        return ResultadoReserva(
                            StatusReserva.ITEM_NAO_ENCONTRADO, f"Item {item_id} não encontrado"
                        )
                    return ResultadoReserva(
                        StatusReserva.ESTOQUE_INSUFICIENTE,
                        f"Saldo insuficiente para reservar {quantidade} unidade(s) do item {item_id}",
                    )
                await self._repo.registrar_movimentacao(
                    item_id, TipoMovimentacao.RESERVA, quantidade, pedido_id, barraca_id
                )
                # 3.5 Reconfere a posse imediatamente antes do COMMIT: se o lease
                #     foi perdido (TTL vencido sem renovação, Redis reiniciado,
                #     lock tomado por outra instância), descarta a transação em vez
                #     de disputar a seção crítica com a nova dona do lock.
                if not await self._posse_confirmada(item_id, request_uuid):
                    precisa_liberar_lock = False
                    await self._session.rollback()
                    return ResultadoReserva(
                        StatusReserva.ESTOQUE_BLOQUEADO,
                        "Lease do lock foi perdido durante a reserva; operação descartada",
                    )
                await self._session.commit()
                resumo = ItemResumo.de_item(item)
        except IntegrityError:
            # Corrida de idempotência: outra transação registrou a reserva deste
            # par (pedido, item) — unique pedido_id+item_id+tipo. Só devolve
            # CONFIRMADO depois de reconferir a linha existente: o item tem de
            # ser o mesmo E a quantidade tem de bater.
            await self._session.rollback()
            existente = await self._repo.buscar_movimentacao(
                pedido_id, TipoMovimentacao.RESERVA, item_id, barraca_id
            )
            if existente is None:
                logger.exception(
                    "Violação de integridade inesperada na reserva do item %s (pedido %s)",
                    item_id,
                    pedido_id,
                )
                raise
            if existente.quantidade != quantidade:
                return ResultadoReserva(
                    StatusReserva.CONFLITO_IDEMPOTENCIA,
                    "Item já reservado neste pedido com quantidade diferente",
                )
            logger.info(
                "Idempotência acionada por corrida concorrente (pedido %s, item %s)",
                pedido_id,
                item_id,
            )
            item = await self._repo.buscar_item(item_id, barraca_id)
            return ResultadoReserva(
                StatusReserva.CONFIRMADO,
                "Reserva já registrada para este item do pedido (idempotente)",
                ItemResumo.de_item(item) if item else None,
            )
        except SQLAlchemyError:
            await self._session.rollback()
            logger.exception("Falha ao persistir reserva do item %s", item_id)
            raise
        finally:
            # 4. Liberação do lock com checagem de propriedade (ADR-004).
            #    Se a posse já foi perdida antes do COMMIT, o lock não é nosso:
            #    liberar de novo só geraria um EVAL inútil e um warning falso.
            if precisa_liberar_lock:
                await self._liberar_lock(item_id, request_uuid)

        # 5. Evento best-effort (nunca bloqueia a operação já commitada).
        await self._publicar(
            TipoMovimentacao.RESERVA, item_id, pedido_id, quantidade, resumo
        )
        return ResultadoReserva(StatusReserva.CONFIRMADO, "Estoque reservado com sucesso", resumo)

    # ------------------------------------------------------------------
    # Liberação (cancelamento)
    # ------------------------------------------------------------------
    async def liberar(
        self,
        *,
        item_id: uuid.UUID,
        quantidade: int,
        pedido_id: uuid.UUID,
        request_uuid: uuid.UUID,
        barraca_id: uuid.UUID = BARRACA_PADRAO_ID,
    ) -> ResultadoLiberacao:
        if not quantidade_valida(quantidade):
            logger.warning("Liberação recusada: quantidade inválida (%r)", quantidade)
            return ResultadoLiberacao(
                StatusLiberacao.QUANTIDADE_INVALIDA,
                f"quantidade deve ser um inteiro maior que zero (recebido: {quantidade!r})",
            )

        if (
            await self._repo.buscar_movimentacao(
                pedido_id, TipoMovimentacao.LIBERACAO, item_id, barraca_id
            )
            is not None
        ):
            logger.info("Liberação idempotente (pedido %s, item %s já liberado)", pedido_id, item_id)
            return ResultadoLiberacao(
                StatusLiberacao.JA_APLICADA,
                "Liberação já aplicada para este item do pedido (idempotente)",
            )

        reserva = await self._repo.buscar_movimentacao(
            pedido_id, TipoMovimentacao.RESERVA, item_id, barraca_id
        )
        if reserva is None:
            return ResultadoLiberacao(
                StatusLiberacao.RESERVA_NAO_ENCONTRADA,
                "Nenhuma reserva registrada para este item do pedido",
            )
        if reserva.quantidade != quantidade:
            return ResultadoLiberacao(
                StatusLiberacao.PARAMETROS_DIVERGENTES,
                "Quantidade diverge da reserva registrada para este item",
            )

        try:
            adquirido = await self._lock.adquirir(item_id, request_uuid)
        except LockIndisponivelError as exc:
            logger.error("Liberação recusada: %s", exc)
            return ResultadoLiberacao(
                StatusLiberacao.ESTOQUE_BLOQUEADO,
                "Serviço de locking indisponível; liberação recusada (fail closed)",
            )
        if not adquirido:
            return ResultadoLiberacao(
                StatusLiberacao.ESTOQUE_BLOQUEADO,
                "Item bloqueado por outra operação; tente novamente",
            )

        precisa_liberar_lock = True
        try:
            async with self._lock.manter_vivo(item_id, request_uuid):
                item = await self._repo.liberar_atomico(item_id, quantidade, barraca_id)
                if item is None:
                    await self._session.rollback()
                    return ResultadoLiberacao(
                        StatusLiberacao.INCONSISTENCIA,
                        "Saldo reservado insuficiente para liberar a quantidade informada",
                    )
                await self._repo.registrar_movimentacao(
                    item_id, TipoMovimentacao.LIBERACAO, quantidade, pedido_id, barraca_id
                )
                if not await self._posse_confirmada(item_id, request_uuid):
                    precisa_liberar_lock = False
                    await self._session.rollback()
                    return ResultadoLiberacao(
                        StatusLiberacao.ESTOQUE_BLOQUEADO,
                        "Lease do lock foi perdido durante a liberação; operação descartada",
                    )
                await self._session.commit()
                resumo = ItemResumo.de_item(item)
        except IntegrityError:
            # Corrida de idempotência na liberação deste par (pedido, item):
            # só devolve JA_APLICADA se a linha existente for deste item.
            await self._session.rollback()
            existente = await self._repo.buscar_movimentacao(
                pedido_id, TipoMovimentacao.LIBERACAO, item_id, barraca_id
            )
            if existente is None:
                logger.exception(
                    "Violação de integridade inesperada na liberação do item %s (pedido %s)",
                    item_id,
                    pedido_id,
                )
                raise
            return ResultadoLiberacao(
                StatusLiberacao.JA_APLICADA,
                "Liberação já aplicada para este item do pedido (idempotente)",
            )
        except SQLAlchemyError:
            await self._session.rollback()
            logger.exception("Falha ao persistir liberação do item %s", item_id)
            raise
        finally:
            if precisa_liberar_lock:
                await self._liberar_lock(item_id, request_uuid)

        await self._publicar(TipoMovimentacao.LIBERACAO, item_id, pedido_id, quantidade, resumo)
        return ResultadoLiberacao(StatusLiberacao.APLICADA, "Estoque liberado com sucesso", resumo)

    # ------------------------------------------------------------------
    # Consulta
    # ------------------------------------------------------------------
    async def consultar(
        self, item_id: uuid.UUID, barraca_id: uuid.UUID = BARRACA_PADRAO_ID
    ) -> ItemResumo | None:
        item = await self._repo.buscar_item(item_id, barraca_id)
        return ItemResumo.de_item(item) if item is not None else None

    # ------------------------------------------------------------------
    # Internos
    # ------------------------------------------------------------------
    async def _posse_confirmada(self, item_id: uuid.UUID, request_uuid: uuid.UUID) -> bool:
        """Confere se o lock ainda é nosso antes do `COMMIT`.

        Fail closed: Redis fora do ar na checagem ⇒ `False` ⇒ a transação é
        descartada. É preferível recusar uma reserva a commitá-la sem saber se
        a exclusão mútua ainda valia.
        """
        try:
            return await self._lock.confirmar_posse(item_id, request_uuid)
        except LockIndisponivelError as exc:
            logger.error("Não foi possível confirmar a posse do lock de %s: %s", item_id, exc)
            return False

    async def _liberar_lock(self, item_id: uuid.UUID, request_uuid: uuid.UUID) -> None:
        """Libera o lock. Falha aqui não invalida a operação já commitada."""
        try:
            if not await self._lock.liberar(item_id, request_uuid):
                logger.warning(
                    "Lock de %s não pertencia mais a esta requisição na liberação "
                    "(TTL de %ss expirado durante a operação)",
                    item_id,
                    self._lock.ttl_seconds,
                )
        except LockIndisponivelError as exc:
            logger.warning(
                "Não foi possível liberar o lock de %s (%s); o TTL de %ss o fará",
                item_id,
                exc,
                self._lock.ttl_seconds,
            )

    async def _publicar(
        self,
        tipo: TipoMovimentacao,
        item_id: uuid.UUID,
        pedido_id: uuid.UUID,
        quantidade: int,
        resumo: ItemResumo,
    ) -> None:
        evento = novo_evento_estoque_atualizado(
            tipo_movimentacao=tipo.value,
            item_id=item_id,
            pedido_id=pedido_id,
            quantidade=quantidade,
            quantidade_disponivel=resumo.quantidade_disponivel,
            quantidade_reservada=resumo.quantidade_reservada,
            correlation_id=get_correlation_id(),
            request_id=get_request_id(),
        )
        await self._publisher.publicar_estoque_atualizado(evento=evento)
