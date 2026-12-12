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
from collections.abc import Sequence
from contextlib import AsyncExitStack
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from enum import Enum

from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.event_publisher import EventPublisher, NullEventPublisher, novo_evento_estoque_atualizado
from app.config import settings
from app.demo_seed import executar_reestoque_demo, listar_itens_seed_demo
from app.locking.redis_lock import LockIndisponivelError, RedisLockManager
from app.models.cota_terminal import CotaTerminal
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


class StatusAlocacaoCota(str, Enum):
    """Resultado de `AlocarCotaTerminal` (ADR-009 / issue #51)."""

    CONFIRMADO = "CONFIRMADO"
    ESTOQUE_INSUFICIENTE = "ESTOQUE_INSUFICIENTE"
    ESTOQUE_BLOQUEADO = "ESTOQUE_BLOQUEADO"
    ITEM_NAO_ENCONTRADO = "ITEM_NAO_ENCONTRADO"
    CONFLITO_IDEMPOTENCIA = "CONFLITO_IDEMPOTENCIA"
    ENTRADA_INVALIDA = "ENTRADA_INVALIDA"


class StatusConsumoCota(str, Enum):
    """Resultado de `ConfirmarConsumoCota` (ADR-009 / issue #51)."""

    CONFIRMADO = "CONFIRMADO"
    JA_PROCESSADO = "JA_PROCESSADO"
    COTA_INSUFICIENTE = "COTA_INSUFICIENTE"
    ESTOQUE_BLOQUEADO = "ESTOQUE_BLOQUEADO"
    ITEM_NAO_ENCONTRADO = "ITEM_NAO_ENCONTRADO"
    CONFLITO_IDEMPOTENCIA = "CONFLITO_IDEMPOTENCIA"
    ENTRADA_INVALIDA = "ENTRADA_INVALIDA"


class StatusDevolucaoCota(str, Enum):
    """Resultado de `DevolverOuRevogarCota` (ADR-009 / issue #51)."""

    CONFIRMADO = "CONFIRMADO"
    COTA_NAO_ENCONTRADA = "COTA_NAO_ENCONTRADA"
    ESTOQUE_BLOQUEADO = "ESTOQUE_BLOQUEADO"
    ENTRADA_INVALIDA = "ENTRADA_INVALIDA"


class StatusReestoque(str, Enum):
    """Resultado de `Reestocar` via gRPC (issue #91)."""

    CONFIRMADO = "CONFIRMADO"
    ESTOQUE_BLOQUEADO = "ESTOQUE_BLOQUEADO"
    DESABILITADO = "DESABILITADO"


MOTIVOS_DEVOLUCAO_VALIDOS = frozenset({"DEVOLUCAO_VOLUNTARIA", "REVOGACAO_ADMIN"})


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


@dataclass(frozen=True)
class CotaResumo:
    """Projeção imutável de `CotaTerminal` para as respostas gRPC de Escrow."""

    item_id: uuid.UUID
    terminal_id: uuid.UUID
    quantidade_alocada: int
    expira_em: datetime

    @classmethod
    def de_cota(cls, cota: CotaTerminal) -> CotaResumo:
        expira = cota.expira_em
        if expira.tzinfo is None:
            expira = expira.replace(tzinfo=timezone.utc)
        return cls(
            item_id=cota.item_id,
            terminal_id=cota.terminal_id,
            quantidade_alocada=cota.quantidade_alocada,
            expira_em=expira,
        )

    @property
    def expira_em_iso(self) -> str:
        return self.expira_em.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True)
class ResultadoAlocacaoCota:
    status: StatusAlocacaoCota
    mensagem: str
    cotas: tuple[CotaResumo, ...] = ()

    @property
    def sucesso(self) -> bool:
        return self.status is StatusAlocacaoCota.CONFIRMADO


@dataclass(frozen=True)
class ResultadoConsumoCota:
    status: StatusConsumoCota
    mensagem: str
    ja_processado: bool = False
    cotas: tuple[CotaResumo, ...] = ()

    @property
    def sucesso(self) -> bool:
        return self.status in (StatusConsumoCota.CONFIRMADO, StatusConsumoCota.JA_PROCESSADO)


@dataclass(frozen=True)
class ResultadoDevolucaoCota:
    status: StatusDevolucaoCota
    mensagem: str
    cotas: tuple[CotaResumo, ...] = ()

    @property
    def sucesso(self) -> bool:
        return self.status is StatusDevolucaoCota.CONFIRMADO


@dataclass(frozen=True)
class ResultadoReestoque:
    status: StatusReestoque
    mensagem: str
    itens_restaurados: int = 0

    @property
    def sucesso(self) -> bool:
        return self.status is StatusReestoque.CONFIRMADO


def _agregar_itens(itens: Sequence[tuple[uuid.UUID, int]]) -> dict[uuid.UUID, int] | None:
    """Agrega pares (item_id, quantidade) em ordem determinística; devolve None se inválido."""
    agregado: dict[uuid.UUID, int] = {}
    for item_id, quantidade in itens:
        if not quantidade_valida(quantidade):
            return None
        agregado[item_id] = agregado.get(item_id, 0) + quantidade
    return dict(sorted(agregado.items(), key=lambda par: str(par[0])))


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

        # 2. Lock distribuído multi-tenant — fail closed quando o Redis não responde.
        try:
            adquirido = await self._lock.adquirir(item_id, request_uuid, barraca_id=barraca_id)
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
            async with self._lock.manter_vivo(item_id, request_uuid, barraca_id=barraca_id):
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
                if not await self._posse_confirmada(item_id, request_uuid, barraca_id):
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
                await self._liberar_lock(item_id, request_uuid, barraca_id)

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
            adquirido = await self._lock.adquirir(item_id, request_uuid, barraca_id=barraca_id)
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
            async with self._lock.manter_vivo(item_id, request_uuid, barraca_id=barraca_id):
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
                if not await self._posse_confirmada(item_id, request_uuid, barraca_id):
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
                await self._liberar_lock(item_id, request_uuid, barraca_id)

        await self._publicar(TipoMovimentacao.LIBERACAO, item_id, pedido_id, quantidade, resumo)
        return ResultadoLiberacao(StatusLiberacao.APLICADA, "Estoque liberado com sucesso", resumo)

    # ------------------------------------------------------------------
    # Padrão Escrow — alocação, consumo offline, devolução/revogação e listagem
    # (ADR-008, ADR-009 / issue #51)
    # ------------------------------------------------------------------
    async def alocar_cota(
        self,
        *,
        barraca_id: uuid.UUID,
        terminal_id: uuid.UUID,
        itens: Sequence[tuple[uuid.UUID, int]],
        request_uuid: uuid.UUID,
        ttl_segundos: int = 0,
    ) -> ResultadoAlocacaoCota:
        """Transfere quantidade de `itens.quantidade_disponivel` para `cotas_terminais`."""
        if not itens:
            return ResultadoAlocacaoCota(
                StatusAlocacaoCota.ENTRADA_INVALIDA, "itens não pode ser vazio"
            )
        if ttl_segundos < 0:
            return ResultadoAlocacaoCota(
                StatusAlocacaoCota.ENTRADA_INVALIDA, "ttl_segundos não pode ser negativo"
            )
        agregado = _agregar_itens(itens)
        if agregado is None:
            return ResultadoAlocacaoCota(
                StatusAlocacaoCota.ENTRADA_INVALIDA,
                "todas as quantidades devem ser inteiros maiores que zero",
            )

        # Idempotência da requisição de alocação (por request_uuid)
        existentes = await self._repo.buscar_movimentacoes_por_pedido(
            request_uuid, TipoMovimentacao.ALOCACAO_COTA, barraca_id
        )
        if existentes:
            mapa_existente = {m.item_id: m.quantidade for m in existentes}
            if mapa_existente != agregado:
                return ResultadoAlocacaoCota(
                    StatusAlocacaoCota.CONFLITO_IDEMPOTENCIA,
                    "request_uuid já utilizado com itens/quantidades diferentes",
                )
            cotas_atuais = await self.listar_cotas(barraca_id, terminal_id)
            return ResultadoAlocacaoCota(
                StatusAlocacaoCota.CONFIRMADO,
                "Alocação já registrada para este request_uuid (idempotente)",
                cotas_atuais,
            )

        item_ids = list(agregado.keys())
        adquiridos = await self._adquirir_locks_ordenados(item_ids, request_uuid, barraca_id)
        if adquiridos is None:
            return ResultadoAlocacaoCota(
                StatusAlocacaoCota.ESTOQUE_BLOQUEADO,
                "Item bloqueado por outra operação ou serviço de locking indisponível",
            )

        ttl_efetivo = ttl_segundos if ttl_segundos > 0 else settings.escrow_ttl_padrao_segundos
        expira_em = datetime.now(timezone.utc) + timedelta(seconds=ttl_efetivo)

        precisa_liberar = True
        try:
            async with AsyncExitStack() as stack:
                for iid in adquiridos:
                    await stack.enter_async_context(
                        self._lock.manter_vivo(iid, request_uuid, barraca_id=barraca_id)
                    )

                for iid, qtd in agregado.items():
                    item = await self._repo.reservar_atomico(iid, qtd, barraca_id)
                    if item is None:
                        await self._session.rollback()
                        if await self._repo.buscar_item(iid, barraca_id) is None:
                            return ResultadoAlocacaoCota(
                                StatusAlocacaoCota.ITEM_NAO_ENCONTRADO,
                                f"Item {iid} não encontrado na barraca {barraca_id}",
                            )
                        return ResultadoAlocacaoCota(
                            StatusAlocacaoCota.ESTOQUE_INSUFICIENTE,
                            f"Saldo insuficiente para alocar {qtd} unidade(s) do item {iid}",
                        )
                    await self._repo.upsert_cota_terminal(
                        barraca_id=barraca_id,
                        item_id=iid,
                        terminal_id=terminal_id,
                        quantidade=qtd,
                        expira_em=expira_em,
                    )
                    await self._repo.registrar_movimentacao(
                        iid, TipoMovimentacao.ALOCACAO_COTA, qtd, request_uuid, barraca_id
                    )

                if not await self._confirmar_posse_todos(adquiridos, request_uuid, barraca_id):
                    precisa_liberar = False
                    await self._session.rollback()
                    return ResultadoAlocacaoCota(
                        StatusAlocacaoCota.ESTOQUE_BLOQUEADO,
                        "Lease do lock perdido durante a alocação de cota; operação descartada",
                    )

                await self._session.commit()
        except IntegrityError:
            await self._session.rollback()
            existentes = await self._repo.buscar_movimentacoes_por_pedido(
                request_uuid, TipoMovimentacao.ALOCACAO_COTA, barraca_id
            )
            if not existentes:
                raise
            if {m.item_id: m.quantidade for m in existentes} != agregado:
                return ResultadoAlocacaoCota(
                    StatusAlocacaoCota.CONFLITO_IDEMPOTENCIA,
                    "request_uuid já utilizado com itens/quantidades diferentes",
                )
            cotas_atuais = await self.listar_cotas(barraca_id, terminal_id)
            return ResultadoAlocacaoCota(
                StatusAlocacaoCota.CONFIRMADO,
                "Alocação já registrada para este request_uuid (idempotente)",
                cotas_atuais,
            )
        except SQLAlchemyError:
            await self._session.rollback()
            logger.exception("Falha ao alocar cota para terminal %s", terminal_id)
            raise
        finally:
            if precisa_liberar:
                await self._liberar_locks(adquiridos, request_uuid, barraca_id)

        cotas_finais = await self.listar_cotas(barraca_id, terminal_id)
        return ResultadoAlocacaoCota(
            StatusAlocacaoCota.CONFIRMADO,
            "Cota alocada com sucesso para o terminal",
            cotas_finais,
        )

    async def confirmar_consumo_cota(
        self,
        *,
        barraca_id: uuid.UUID,
        terminal_id: uuid.UUID,
        itens: Sequence[tuple[uuid.UUID, int]],
        pedido_id: uuid.UUID,
        request_uuid: uuid.UUID,
    ) -> ResultadoConsumoCota:
        """Abate venda offline da cota do terminal (idempotente por `pedido_id`)."""
        if not itens:
            return ResultadoConsumoCota(
                StatusConsumoCota.ENTRADA_INVALIDA, "itens não pode ser vazio"
            )
        agregado = _agregar_itens(itens)
        if agregado is None:
            return ResultadoConsumoCota(
                StatusConsumoCota.ENTRADA_INVALIDA,
                "todas as quantidades devem ser inteiros maiores que zero",
            )

        # Idempotência por pedido_id gerado offline
        existentes = await self._repo.buscar_movimentacoes_por_pedido(
            pedido_id, TipoMovimentacao.CONSUMO_COTA, barraca_id
        )
        if existentes:
            if {m.item_id: m.quantidade for m in existentes} != agregado:
                return ResultadoConsumoCota(
                    StatusConsumoCota.CONFLITO_IDEMPOTENCIA,
                    "pedido_id já consumido com itens/quantidades divergentes",
                )
            cotas_atuais = await self.listar_cotas(barraca_id, terminal_id)
            return ResultadoConsumoCota(
                StatusConsumoCota.JA_PROCESSADO,
                "Consumo deste pedido já foi processado anteriormente (idempotente)",
                ja_processado=True,
                cotas=cotas_atuais,
            )

        item_ids = list(agregado.keys())
        adquiridos = await self._adquirir_locks_ordenados(item_ids, request_uuid, barraca_id)
        if adquiridos is None:
            return ResultadoConsumoCota(
                StatusConsumoCota.ESTOQUE_BLOQUEADO,
                "Item bloqueado por outra operação ou serviço de locking indisponível",
            )

        precisa_liberar = True
        try:
            async with AsyncExitStack() as stack:
                for iid in adquiridos:
                    await stack.enter_async_context(
                        self._lock.manter_vivo(iid, request_uuid, barraca_id=barraca_id)
                    )

                for iid, qtd in agregado.items():
                    cota = await self._repo.consumir_cota_atomico(
                        barraca_id=barraca_id,
                        item_id=iid,
                        terminal_id=terminal_id,
                        quantidade=qtd,
                    )
                    if cota is None:
                        await self._session.rollback()
                        if await self._repo.buscar_item(iid, barraca_id) is None:
                            return ResultadoConsumoCota(
                                StatusConsumoCota.ITEM_NAO_ENCONTRADO,
                                f"Item {iid} não encontrado na barraca {barraca_id}",
                            )
                        return ResultadoConsumoCota(
                            StatusConsumoCota.COTA_INSUFICIENTE,
                            f"Cota insuficiente no terminal {terminal_id} para consumir {qtd} unidade(s) do item {iid}",
                        )
                    await self._repo.abater_reservada_atomico(iid, qtd, barraca_id)
                    await self._repo.registrar_movimentacao(
                        iid, TipoMovimentacao.CONSUMO_COTA, qtd, pedido_id, barraca_id
                    )

                if not await self._confirmar_posse_todos(adquiridos, request_uuid, barraca_id):
                    precisa_liberar = False
                    await self._session.rollback()
                    return ResultadoConsumoCota(
                        StatusConsumoCota.ESTOQUE_BLOQUEADO,
                        "Lease do lock perdido durante confirmação de consumo; operação descartada",
                    )

                await self._session.commit()
        except IntegrityError:
            await self._session.rollback()
            existentes = await self._repo.buscar_movimentacoes_por_pedido(
                pedido_id, TipoMovimentacao.CONSUMO_COTA, barraca_id
            )
            if not existentes:
                raise
            if {m.item_id: m.quantidade for m in existentes} != agregado:
                return ResultadoConsumoCota(
                    StatusConsumoCota.CONFLITO_IDEMPOTENCIA,
                    "pedido_id já consumido com itens/quantidades divergentes",
                )
            cotas_atuais = await self.listar_cotas(barraca_id, terminal_id)
            return ResultadoConsumoCota(
                StatusConsumoCota.JA_PROCESSADO,
                "Consumo deste pedido já foi processado anteriormente (idempotente)",
                ja_processado=True,
                cotas=cotas_atuais,
            )
        except SQLAlchemyError:
            await self._session.rollback()
            logger.exception("Falha ao confirmar consumo de cota (pedido %s)", pedido_id)
            raise
        finally:
            if precisa_liberar:
                await self._liberar_locks(adquiridos, request_uuid, barraca_id)

        cotas_finais = await self.listar_cotas(barraca_id, terminal_id)
        return ResultadoConsumoCota(
            StatusConsumoCota.CONFIRMADO,
            "Consumo de cota confirmado com sucesso",
            ja_processado=False,
            cotas=cotas_finais,
        )

    async def devolver_ou_revogar_cota(
        self,
        *,
        barraca_id: uuid.UUID,
        terminal_id: uuid.UUID,
        itens: Sequence[tuple[uuid.UUID, int]],
        motivo: str,
        request_uuid: uuid.UUID,
    ) -> ResultadoDevolucaoCota:
        """Devolve cota não utilizada ao saldo da barraca (voluntária ou revogação ADMIN)."""
        if motivo not in MOTIVOS_DEVOLUCAO_VALIDOS:
            return ResultadoDevolucaoCota(
                StatusDevolucaoCota.ENTRADA_INVALIDA,
                f"motivo deve ser DEVOLUCAO_VOLUNTARIA ou REVOGACAO_ADMIN (recebido: {motivo!r})",
            )

        tipo_mov = (
            TipoMovimentacao.DEVOLUCAO_COTA
            if motivo == "DEVOLUCAO_VOLUNTARIA"
            else TipoMovimentacao.REVOGACAO_ADMIN
        )

        # Idempotência por request_uuid
        existentes = await self._repo.buscar_movimentacoes_por_pedido(
            request_uuid, tipo_mov, barraca_id
        )
        if existentes:
            cotas_remanescentes = await self.listar_cotas(barraca_id, terminal_id)
            return ResultadoDevolucaoCota(
                StatusDevolucaoCota.CONFIRMADO,
                "Devolução/revogação já registrada para este request_uuid (idempotente)",
                cotas_remanescentes,
            )

        devolver_tudo = len(itens) == 0
        agregado: dict[uuid.UUID, int]
        if devolver_tudo:
            cotas_ativas = await self._repo.listar_cotas(
                barraca_id, terminal_id, apenas_positivas=True
            )
            if not cotas_ativas:
                return ResultadoDevolucaoCota(
                    StatusDevolucaoCota.COTA_NAO_ENCONTRADA,
                    f"Nenhuma cota ativa encontrada para o terminal {terminal_id}",
                )
            item_ids = sorted({c.item_id for c in cotas_ativas}, key=str)
            agregado = {}
        else:
            parsed = _agregar_itens(itens)
            if parsed is None:
                return ResultadoDevolucaoCota(
                    StatusDevolucaoCota.ENTRADA_INVALIDA,
                    "todas as quantidades devem ser inteiros maiores que zero",
                )
            agregado = parsed
            item_ids = list(agregado.keys())

        adquiridos = await self._adquirir_locks_ordenados(item_ids, request_uuid, barraca_id)
        if adquiridos is None:
            return ResultadoDevolucaoCota(
                StatusDevolucaoCota.ESTOQUE_BLOQUEADO,
                "Item bloqueado por outra operação ou serviço de locking indisponível",
            )

        precisa_liberar = True
        try:
            async with AsyncExitStack() as stack:
                for iid in adquiridos:
                    await stack.enter_async_context(
                        self._lock.manter_vivo(iid, request_uuid, barraca_id=barraca_id)
                    )

                movimentou_algo = False
                if devolver_tudo:
                    for iid in adquiridos:
                        cota_atual = await self._repo.buscar_cota_terminal(
                            barraca_id, iid, terminal_id
                        )
                        if cota_atual is None or cota_atual.quantidade_alocada <= 0:
                            continue
                        qtd = cota_atual.quantidade_alocada
                        debitada = await self._repo.consumir_cota_atomico(
                            barraca_id=barraca_id,
                            item_id=iid,
                            terminal_id=terminal_id,
                            quantidade=qtd,
                        )
                        if debitada is None:
                            continue
                        await self._repo.devolver_cota_para_disponivel(iid, qtd, barraca_id)
                        await self._repo.registrar_movimentacao(
                            iid, tipo_mov, qtd, request_uuid, barraca_id
                        )
                        movimentou_algo = True

                    if not movimentou_algo:
                        await self._session.rollback()
                        return ResultadoDevolucaoCota(
                            StatusDevolucaoCota.COTA_NAO_ENCONTRADA,
                            f"Nenhuma cota ativa encontrada para o terminal {terminal_id}",
                        )
                else:
                    for iid, qtd in agregado.items():
                        debitada = await self._repo.consumir_cota_atomico(
                            barraca_id=barraca_id,
                            item_id=iid,
                            terminal_id=terminal_id,
                            quantidade=qtd,
                        )
                        if debitada is None:
                            await self._session.rollback()
                            return ResultadoDevolucaoCota(
                                StatusDevolucaoCota.COTA_NAO_ENCONTRADA,
                                f"Cota ativa insuficiente para devolver {qtd} unidade(s) do item {iid}",
                            )
                        await self._repo.devolver_cota_para_disponivel(iid, qtd, barraca_id)
                        await self._repo.registrar_movimentacao(
                            iid, tipo_mov, qtd, request_uuid, barraca_id
                        )

                if not await self._confirmar_posse_todos(adquiridos, request_uuid, barraca_id):
                    precisa_liberar = False
                    await self._session.rollback()
                    return ResultadoDevolucaoCota(
                        StatusDevolucaoCota.ESTOQUE_BLOQUEADO,
                        "Lease do lock perdido durante devolução/revogação; operação descartada",
                    )

                await self._session.commit()
        except IntegrityError:
            await self._session.rollback()
            existentes = await self._repo.buscar_movimentacoes_por_pedido(
                request_uuid, tipo_mov, barraca_id
            )
            if not existentes:
                raise
            cotas_remanescentes = await self.listar_cotas(barraca_id, terminal_id)
            return ResultadoDevolucaoCota(
                StatusDevolucaoCota.CONFIRMADO,
                "Devolução/revogação já registrada para este request_uuid (idempotente)",
                cotas_remanescentes,
            )
        except SQLAlchemyError:
            await self._session.rollback()
            logger.exception("Falha ao devolver/revogar cota do terminal %s", terminal_id)
            raise
        finally:
            if precisa_liberar:
                await self._liberar_locks(adquiridos, request_uuid, barraca_id)

        cotas_remanescentes = await self.listar_cotas(barraca_id, terminal_id)
        acao = "revogada pelo ADMIN" if motivo == "REVOGACAO_ADMIN" else "devolvida"
        return ResultadoDevolucaoCota(
            StatusDevolucaoCota.CONFIRMADO,
            f"Cota {acao} com sucesso ao saldo da barraca",
            cotas_remanescentes,
        )

    async def listar_cotas(
        self,
        barraca_id: uuid.UUID,
        terminal_id: uuid.UUID | None = None,
    ) -> tuple[CotaResumo, ...]:
        """Lista cotas ativas (`quantidade_alocada > 0`) da barraca (ou de um terminal)."""
        cotas = await self._repo.listar_cotas(barraca_id, terminal_id, apenas_positivas=True)
        return tuple(CotaResumo.de_cota(c) for c in cotas)

    # ------------------------------------------------------------------
    # Consulta
    # ------------------------------------------------------------------
    async def consultar(
        self, item_id: uuid.UUID, barraca_id: uuid.UUID = BARRACA_PADRAO_ID
    ) -> ItemResumo | None:
        item = await self._repo.buscar_item(item_id, barraca_id)
        return ItemResumo.de_item(item) if item is not None else None

    # ------------------------------------------------------------------
    # Reestoque de demonstração via gRPC (issue #91)
    # ------------------------------------------------------------------
    async def reestocar_demo(
        self,
        *,
        request_uuid: uuid.UUID,
        barraca_id: uuid.UUID | None = None,
    ) -> ResultadoReestoque:
        """Restaura saldos de demonstração e limpa cotas sob lock distribuído ordenado."""
        if not settings.permitir_reestoque_demo:
            return ResultadoReestoque(
                StatusReestoque.DESABILITADO,
                "Reestoque de demonstração desabilitado neste ambiente",
            )

        itens_alvo = listar_itens_seed_demo(barraca_id)
        if not itens_alvo:
            return ResultadoReestoque(
                StatusReestoque.CONFIRMADO,
                "Nenhum item de demonstração encontrado para a barraca informada",
                itens_restaurados=0,
            )

        pares_ordenados = sorted(
            {(dados["barraca_id"], dados["id"]) for dados in itens_alvo},
            key=lambda par: (str(par[0]), str(par[1])),
        )
        adquiridos: list[tuple[uuid.UUID, uuid.UUID]] = []
        for bid, iid in pares_ordenados:
            try:
                ok = await self._lock.adquirir(iid, request_uuid, barraca_id=bid)
            except LockIndisponivelError as exc:
                logger.error("Reestoque recusado (fail closed no Redis): %s", exc)
                for bid_acq, iid_acq in reversed(adquiridos):
                    await self._liberar_lock(iid_acq, request_uuid, bid_acq)
                return ResultadoReestoque(
                    StatusReestoque.ESTOQUE_BLOQUEADO,
                    "Serviço de locking indisponível; reestoque recusado (fail closed)",
                )
            if not ok:
                for bid_acq, iid_acq in reversed(adquiridos):
                    await self._liberar_lock(iid_acq, request_uuid, bid_acq)
                return ResultadoReestoque(
                    StatusReestoque.ESTOQUE_BLOQUEADO,
                    "Item bloqueado por outra operação em andamento; tente novamente",
                )
            adquiridos.append((bid, iid))

        precisa_liberar = True
        try:
            async with AsyncExitStack() as stack:
                for bid, iid in adquiridos:
                    await stack.enter_async_context(
                        self._lock.manter_vivo(iid, request_uuid, barraca_id=bid)
                    )

                restaurados = await executar_reestoque_demo(
                    self._session,
                    barraca_id=barraca_id,
                    commit=False,
                )

                for bid, iid in adquiridos:
                    if not await self._posse_confirmada(iid, request_uuid, bid):
                        precisa_liberar = False
                        await self._session.rollback()
                        return ResultadoReestoque(
                            StatusReestoque.ESTOQUE_BLOQUEADO,
                            "Lease do lock perdido durante o reestoque; operação descartada",
                        )

                await self._session.commit()
        except SQLAlchemyError:
            await self._session.rollback()
            logger.exception("Falha ao executar reestoque de demonstração via gRPC")
            raise
        finally:
            if precisa_liberar:
                for bid, iid in reversed(adquiridos):
                    await self._liberar_lock(iid, request_uuid, bid)

        return ResultadoReestoque(
            StatusReestoque.CONFIRMADO,
            "Estoque restaurado com sucesso",
            itens_restaurados=restaurados,
        )

    # ------------------------------------------------------------------
    # Internos
    # ------------------------------------------------------------------
    async def _adquirir_locks_ordenados(
        self,
        item_ids: Sequence[uuid.UUID],
        request_uuid: uuid.UUID,
        barraca_id: uuid.UUID,
    ) -> list[uuid.UUID] | None:
        """Adquire locks Redis em ordem determinística para evitar deadlock entre itens."""
        ordenados = sorted(set(item_ids), key=str)
        adquiridos: list[uuid.UUID] = []
        for iid in ordenados:
            try:
                ok = await self._lock.adquirir(iid, request_uuid, barraca_id=barraca_id)
            except LockIndisponivelError as exc:
                logger.error("Lock multi-item recusado (fail closed): %s", exc)
                await self._liberar_locks(adquiridos, request_uuid, barraca_id)
                return None
            if not ok:
                await self._liberar_locks(adquiridos, request_uuid, barraca_id)
                return None
            adquiridos.append(iid)
        return adquiridos

    async def _confirmar_posse_todos(
        self,
        item_ids: Sequence[uuid.UUID],
        request_uuid: uuid.UUID,
        barraca_id: uuid.UUID,
    ) -> bool:
        for iid in item_ids:
            if not await self._posse_confirmada(iid, request_uuid, barraca_id):
                return False
        return True

    async def _liberar_locks(
        self,
        item_ids: Sequence[uuid.UUID],
        request_uuid: uuid.UUID,
        barraca_id: uuid.UUID,
    ) -> None:
        for iid in reversed(item_ids):
            await self._liberar_lock(iid, request_uuid, barraca_id)

    async def _posse_confirmada(
        self,
        item_id: uuid.UUID,
        request_uuid: uuid.UUID,
        barraca_id: uuid.UUID | None = None,
    ) -> bool:
        """Confere se o lock ainda é nosso antes do `COMMIT`.

        Fail closed: Redis fora do ar na checagem ⇒ `False` ⇒ a transação é
        descartada. É preferível recusar uma reserva a commitá-la sem saber se
        a exclusão mútua ainda valia.
        """
        try:
            return await self._lock.confirmar_posse(item_id, request_uuid, barraca_id=barraca_id)
        except LockIndisponivelError as exc:
            logger.error("Não foi possível confirmar a posse do lock de %s: %s", item_id, exc)
            return False

    async def _liberar_lock(
        self,
        item_id: uuid.UUID,
        request_uuid: uuid.UUID,
        barraca_id: uuid.UUID | None = None,
    ) -> None:
        """Libera o lock. Falha aqui não invalida a operação já commitada."""
        try:
            if not await self._lock.liberar(item_id, request_uuid, barraca_id=barraca_id):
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
