"""Serviço de domínio para pedidos (online e sincronização offline em lote).

Orquestra: validação → gRPC (reserva / consumo de cota Escrow) → persistência → SQS.
Toda a lógica de negócio fica aqui; routers e repositórios são sem estado.

Ordem dos efeitos externos (correção do review do PR #26):

1. reserva de estoque ou consumo de cota via gRPC;
2. persistência do pedido **com commit** — o commit acontece aqui, e não na
   dependência `get_db`, para que o evento não seja publicado antes do pedido
   existir de fato;
3. só então o evento `PedidoCriado` vai para o SQS.

Se a persistência falhar depois da reserva online, o estoque é **compensado**
(`ReleaseReserva` de tudo que foi reservado) e nenhum evento é publicado.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Sequence
from decimal import Decimal

from fastapi import HTTPException, status
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.estoque_client import (
    CotaTerminalResult,
    EstoqueClient,
    StatusCota,
    StatusReserva,
)
from app.clients.sqs_client import SQSClient
from app.config import settings
from app.models.enums import StatusPedido
from app.models.pedido import Pedido
from app.repositories.pedido_repository import PedidoRepository
from app.schemas.cota import (
    ResultadoVendaSync,
    SincronizarOfflineRequest,
    SincronizarOfflineResponse,
)
from app.schemas.pedido import ItemPedidoCreate, PedidoCreate
from app.schemas.produto import CATALOGO_PRODUTOS_MAP
from app.services.cota_helpers import cota_result_para_response, raise_for_cota_status
from app.telemetry import get_correlation_id, get_request_id
from app.tenancy import BARRACA_PADRAO_ID

logger = logging.getLogger(__name__)

_NAMESPACE_PEDIDO = "caixanamao/pedidos"

# Limite do NUMERIC(12,2): validado aqui para não virar erro 500 no banco.
TOTAL_MAXIMO = Decimal("9999999999.99")


def _validar_total(total: Decimal) -> None:
    """Recusa (422) um total que não cabe no NUMERIC(12,2) da coluna `pedidos.total`."""
    if total > TOTAL_MAXIMO:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "Total do pedido excede o limite suportado pela coluna NUMERIC(12,2): "
                f"{total}"
            ),
        )


def _validar_itens_catalogo_online(
    itens: Sequence[ItemPedidoCreate], barraca_id: uuid.UUID
) -> None:
    """Impede adulteração de preço ou compra cross-tenant para itens do catálogo."""
    for item in itens:
        base = CATALOGO_PRODUTOS_MAP.get(item.item_id)
        if base is None:
            continue
        if base["barraca_id"] != barraca_id:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Item {item.item_id} não pertence à barraca informada",
            )
        if Decimal(str(item.preco_unitario)) != base["preco"]:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=(
                    f"Preço unitário divergente do catálogo para {base['nome']} "
                    f"(esperado: {base['preco']})"
                ),
            )


# Publicações de eventos em voo (best-effort). Ficam registradas para não serem
# coletadas pelo GC no meio do envio e para poderem ser aguardadas por
# `aguardar_publicacoes()` (testes e shutdown gracioso).
_tarefas_publicacao: set[asyncio.Task[None]] = set()


def _agendar_publicacao(funcao, **kwargs) -> None:
    """Agenda a publicação (síncrona, boto3) em thread e **não** aguarda.

    Publicar dentro do handler somaria a latência do broker à resposta do POST
    (com a fila inalcançável, ~7s medidos) e ainda bloquearia o event loop, já
    que o cliente boto3 é síncrono. A operação está commitada e a publicação é
    best-effort (ADR-005): o que importa é a ordem (depois do commit), não a
    espera.
    """
    tarefa = asyncio.create_task(asyncio.to_thread(funcao, **kwargs))
    _tarefas_publicacao.add(tarefa)
    tarefa.add_done_callback(_tarefas_publicacao.discard)


async def aguardar_publicacoes() -> None:
    """Aguarda as publicações de eventos em voo (shutdown gracioso e testes)."""
    while _tarefas_publicacao:
        await asyncio.gather(*list(_tarefas_publicacao), return_exceptions=True)
        # `gather` sobre tarefas já concluídas retorna sem ceder o controle: sem este
        # `sleep(0)` o laço giraria em busy loop antes de o callback de conclusão
        # (que limpa o conjunto) rodar.
        await asyncio.sleep(0)


def pedido_id_idempotente(chave: str) -> uuid.UUID:
    """Deriva um `pedido_id` determinístico a partir da chave do cliente.

    Mesma chave ⇒ mesmo `pedido_id` ⇒ o servico-estoque deduplica a reserva pelo
    par (pedido_id, item_id) e o retry do cliente (timeout de rede) não reserva
    estoque nem cria pedido em duplicidade.
    """
    return uuid.uuid5(uuid.NAMESPACE_URL, f"{_NAMESPACE_PEDIDO}/{chave}")


def preparar_pedido_async(
    *,
    barraca_id: uuid.UUID,
    payload: PedidoCreate,
    idempotency_key: str | None = None,
) -> tuple[uuid.UUID, Decimal]:
    """Valida catálogo/preços localmente e deriva `pedido_id` sem tocar banco nem gRPC (issue #95)."""
    _validar_itens_catalogo_online(payload.itens, barraca_id)
    total = sum(
        (Decimal(str(item.preco_unitario)) * item.quantidade for item in payload.itens),
        Decimal(0),
    )
    _validar_total(total)
    pedido_id = pedido_id_idempotente(idempotency_key) if idempotency_key else uuid.uuid4()
    return pedido_id, total


class PedidoService:
    def __init__(
        self,
        db: AsyncSession,
        estoque: EstoqueClient,
        sqs: SQSClient,
    ) -> None:
        self._db = db
        self._repo = PedidoRepository(db)
        self._estoque = estoque
        self._sqs = sqs

    async def criar_pedido(
        self,
        vendedor_id: uuid.UUID,
        payload: PedidoCreate,
        idempotency_key: str | None = None,
        barraca_id: uuid.UUID = BARRACA_PADRAO_ID,
    ) -> Pedido:
        """Wrapper retrocompatível de `criar_pedido_com_status`."""
        pedido, _ = await self.criar_pedido_com_status(
            vendedor_id=vendedor_id,
            payload=payload,
            idempotency_key=idempotency_key,
            barraca_id=barraca_id,
        )
        return pedido

    async def criar_pedido_com_status(
        self,
        vendedor_id: uuid.UUID,
        payload: PedidoCreate,
        idempotency_key: str | None = None,
        barraca_id: uuid.UUID = BARRACA_PADRAO_ID,
        *,
        pedido_id_fornecido: uuid.UUID | None = None,
        terminal_id: uuid.UUID | None = None,
    ) -> tuple[Pedido, bool]:
        """Fluxo completo de criação de pedido online (arquitetura §3.2 e consumidor SQS #95).

        Retorna `(pedido, criado_novo)` onde `criado_novo=False` indica replay
        idempotente (mesma `Idempotency-Key` ou reentrega SQS do mesmo `pedido_id`),
        permitindo evitar eventos de auditoria e reservas duplicadas.
        """
        if pedido_id_fornecido is not None:
            pedido_id = pedido_id_fornecido
        elif idempotency_key:
            pedido_id = pedido_id_idempotente(idempotency_key)
        else:
            pedido_id = uuid.uuid4()

        # Retry do mesmo cliente (Idempotency-Key) ou reentrega SQS em Competing Consumers.
        if idempotency_key is not None or pedido_id_fornecido is not None:
            existente = await self._repo.get_by_id(pedido_id)
            if existente is not None:
                if existente.vendedor_id != vendedor_id or existente.barraca_id != barraca_id:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Idempotency-Key já utilizada por outro vendedor",
                    )
                logger.info(
                    "Replay idempotente do pedido %s (pedido já persistido anteriormente)",
                    pedido_id,
                )
                return existente, False

        _validar_itens_catalogo_online(payload.itens, barraca_id)

        total = sum(
            (Decimal(str(item.preco_unitario)) * item.quantidade for item in payload.itens),
            Decimal(0),
        )
        _validar_total(total)

        # 1. Reserva todos os itens — se qualquer um falhar, compensa os anteriores.
        reservas_feitas: list[tuple[uuid.UUID, int, uuid.UUID]] = []
        try:
            for item in payload.itens:
                result = await self._estoque.check_and_reserve(
                    item_id=item.item_id,
                    quantidade=item.quantidade,
                    pedido_id=pedido_id,
                    request_uuid=uuid.uuid4(),
                    barraca_id=barraca_id,
                )

                if not result.sucesso:
                    await self._release_all(reservas_feitas, barraca_id=barraca_id)
                    _raise_for_reserva_status(result.status, item.item_id)

                reservas_feitas.append((item.item_id, item.quantidade, pedido_id))

        except HTTPException:
            raise
        except Exception as exc:
            await self._release_all(reservas_feitas, barraca_id=barraca_id)
            logger.error("Erro inesperado ao reservar estoque: %s", exc)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Serviço de estoque temporariamente indisponível",
            ) from exc

        # 2. Persiste e faz o COMMIT antes de publicar qualquer evento.
        try:
            pedido = await self._repo.create(
                vendedor_id=vendedor_id,
                itens=payload.itens,
                total=total,
                pedido_id=pedido_id,
                barraca_id=barraca_id,
                terminal_id=terminal_id,
            )
            await self._db.commit()
        except IntegrityError as exc:
            # Corrida de idempotência: outra requisição com a mesma chave gravou o
            # pedido primeiro. Devolve o que existe (as reservas são idempotentes).
            await self._db.rollback()
            existente = await self._repo.get_by_id(pedido_id)
            if (
                existente is not None
                and existente.vendedor_id == vendedor_id
                and existente.barraca_id == barraca_id
            ):
                logger.info("Pedido %s criado por requisição concorrente (idempotente)", pedido_id)
                return existente, False
            await self._release_all(reservas_feitas, barraca_id=barraca_id)
            logger.error("Falha de integridade ao persistir o pedido %s: %s", pedido_id, exc)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="Falha ao persistir o pedido",
            ) from exc
        except SQLAlchemyError as exc:
            # Sem pedido no banco não pode haver estoque preso: compensa.
            await self._db.rollback()
            await self._release_all(reservas_feitas, barraca_id=barraca_id)
            logger.exception("Falha ao persistir o pedido %s — estoque compensado", pedido_id)
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Falha ao persistir o pedido; estoque liberado",
            ) from exc

        # 3. Publica o evento (best-effort) — só depois do commit e SEM bloquear a
        #    resposta: o envio do boto3 é síncrono e roda em thread (ver
        #    `_agendar_publicacao`).
        _agendar_publicacao(
            self._sqs.publish_pedido_criado,
            pedido_id=pedido.id,
            vendedor_id=vendedor_id,
            total=str(total),
            itens=[
                {
                    "item_id": str(i.item_id),
                    "quantidade": i.quantidade,
                    "preco_unitario": str(i.preco_unitario),
                }
                for i in payload.itens
            ],
            correlation_id=get_correlation_id(),
            request_id=get_request_id(),
        )

        logger.info(
            "Pedido criado com sucesso: id=%s vendedor=%s barraca=%s",
            pedido.id,
            vendedor_id,
            barraca_id,
        )
        return pedido, True

    async def sincronizar_offline(
        self,
        vendedor_id: uuid.UUID,
        barraca_id: uuid.UUID,
        payload: SincronizarOfflineRequest,
    ) -> SincronizarOfflineResponse:
        """Sincroniza em lote vendas feitas offline contra a cota Escrow do terminal.

        Idempotência garantida em duas camadas (ADR-009):
        - `pedidos_db`: deduplica pelo `pedido_id` UUIDv4 gerado no PWA;
        - `servico-estoque`: `ConfirmarConsumoCota` deduplica pelo mesmo `pedido_id`.

        Falhas por venda (`COTA_INSUFICIENTE`, erro de validação) são isoladas no
        resultado daquela venda; indisponibilidade de transporte (`INDISPONIVEL`)
        interrompe o lote com HTTP 503 + `Retry-After` para retry posterior do PWA.
        """
        resultados: list[ResultadoVendaSync] = []
        ultimas_cotas: list[CotaTerminalResult] | None = None

        for venda in payload.vendas:
            # 1. Idempotência local: venda já registrada em pedidos_db
            existente = await self._repo.get_by_id(venda.pedido_id)
            if existente is not None:
                if existente.barraca_id != barraca_id:
                    resultados.append(
                        ResultadoVendaSync(
                            pedido_id=venda.pedido_id,
                            status="ERRO",
                            mensagem="Pedido já registrado em outra barraca",
                        )
                    )
                    continue
                resultados.append(
                    ResultadoVendaSync(
                        pedido_id=venda.pedido_id,
                        status="SINCRONIZADO_ANTERIORMENTE",
                        mensagem="Venda já sincronizada anteriormente",
                    )
                )
                continue

            itens_normalizados: list[ItemPedidoCreate] = []
            item_fora_da_barraca = False
            for item_offline in venda.itens:
                base = CATALOGO_PRODUTOS_MAP.get(item_offline.item_id)
                if base is not None:
                    if base["barraca_id"] != barraca_id:
                        item_fora_da_barraca = True
                        break
                    itens_normalizados.append(
                        ItemPedidoCreate(
                            item_id=item_offline.item_id,
                            quantidade=item_offline.quantidade,
                            preco_unitario=base["preco"],
                        )
                    )
                else:
                    itens_normalizados.append(item_offline)

            if item_fora_da_barraca:
                resultados.append(
                    ResultadoVendaSync(
                        pedido_id=venda.pedido_id,
                        status="ERRO",
                        mensagem="Item não pertence à barraca informada",
                    )
                )
                continue

            total = sum(
                (Decimal(str(i.preco_unitario)) * i.quantidade for i in itens_normalizados),
                Decimal(0),
            )
            if total > TOTAL_MAXIMO:
                resultados.append(
                    ResultadoVendaSync(
                        pedido_id=venda.pedido_id,
                        status="ERRO",
                        mensagem=(
                            "Total do pedido excede o limite suportado pela coluna "
                            f"NUMERIC(12,2): {total}"
                        ),
                    )
                )
                continue

            # 2. Abate a venda da cota Escrow do terminal no servico-estoque
            consumo = await self._estoque.confirmar_consumo_cota(
                barraca_id=barraca_id,
                terminal_id=payload.terminal_id,
                itens=[(i.item_id, i.quantidade) for i in itens_normalizados],
                pedido_id=venda.pedido_id,
                request_uuid=uuid.uuid4(),
            )

            if consumo.status == StatusCota.INDISPONIVEL:
                raise_for_cota_status(consumo.status, consumo.mensagem)

            if consumo.status == StatusCota.COTA_INSUFICIENTE:
                resultados.append(
                    ResultadoVendaSync(
                        pedido_id=venda.pedido_id,
                        status="ERRO_COTA_INSUFICIENTE",
                        mensagem=consumo.mensagem or "Cota do terminal insuficiente para esta venda",
                    )
                )
                continue

            if not consumo.sucesso:
                resultados.append(
                    ResultadoVendaSync(
                        pedido_id=venda.pedido_id,
                        status="ERRO",
                        mensagem=consumo.mensagem or "Erro ao confirmar consumo da cota",
                    )
                )
                continue

            ultimas_cotas = consumo.cotas

            # 3. Persiste o pedido com o UUID original e timestamp offline
            try:
                pedido = await self._repo.create(
                    vendedor_id=vendedor_id,
                    itens=itens_normalizados,
                    total=total,
                    pedido_id=venda.pedido_id,
                    barraca_id=barraca_id,
                    terminal_id=payload.terminal_id,
                    criado_em=venda.criado_em_offline,
                )
                await self._db.commit()
            except IntegrityError:
                await self._db.rollback()
                existente = await self._repo.get_by_id(venda.pedido_id)
                if existente is not None and existente.barraca_id == barraca_id:
                    resultados.append(
                        ResultadoVendaSync(
                            pedido_id=venda.pedido_id,
                            status="SINCRONIZADO_ANTERIORMENTE",
                            mensagem="Venda já sincronizada por requisição concorrente",
                        )
                    )
                else:
                    resultados.append(
                        ResultadoVendaSync(
                            pedido_id=venda.pedido_id,
                            status="ERRO",
                            mensagem="Conflito de integridade ao persistir venda offline",
                        )
                    )
                continue
            except SQLAlchemyError:
                await self._db.rollback()
                logger.exception(
                    "RECONCILIACAO NECESSARIA: cota Escrow já debitada no servico-estoque "
                    "para pedido=%s (barraca=%s, terminal=%s), mas o commit em pedidos_db "
                    "falhou; o reenvio do PWA recuperará via idempotência (ja_processado)",
                    venda.pedido_id,
                    barraca_id,
                    payload.terminal_id,
                )
                resultados.append(
                    ResultadoVendaSync(
                        pedido_id=venda.pedido_id,
                        status="ERRO",
                        mensagem="Falha temporária ao persistir venda",
                    )
                )
                continue

            # 4. Publica evento PedidoCriado (best-effort, pós-commit)
            _agendar_publicacao(
                self._sqs.publish_pedido_criado,
                pedido_id=pedido.id,
                vendedor_id=vendedor_id,
                total=str(total),
                itens=[
                    {
                        "item_id": str(i.item_id),
                        "quantidade": i.quantidade,
                        "preco_unitario": str(i.preco_unitario),
                    }
                    for i in itens_normalizados
                ],
                correlation_id=get_correlation_id(),
                request_id=get_request_id(),
            )

            status_final = (
                "SINCRONIZADO_ANTERIORMENTE" if consumo.ja_processado else "SINCRONIZADO"
            )
            resultados.append(
                ResultadoVendaSync(
                    pedido_id=venda.pedido_id,
                    status=status_final,
                    mensagem=consumo.mensagem or "Venda sincronizada com sucesso",
                )
            )

        # 5. Opcionalmente devolve a cota restante do terminal após processar o lote
        if payload.devolver_cota_restante:
            devolucao = await self._estoque.devolver_ou_revogar_cota(
                barraca_id=barraca_id,
                terminal_id=payload.terminal_id,
                itens=[],
                motivo="DEVOLUCAO_VOLUNTARIA",
                request_uuid=uuid.uuid4(),
            )
            if devolucao.status == StatusCota.INDISPONIVEL:
                raise_for_cota_status(devolucao.status, devolucao.mensagem)
            if devolucao.sucesso:
                ultimas_cotas = devolucao.cotas
            elif devolucao.status == StatusCota.COTA_NAO_ENCONTRADA:
                ultimas_cotas = []

        # Se nenhuma chamada trouxe snapshot atualizado das cotas (ex.: lote 100% repetido),
        # consulta o saldo atual do terminal para o PWA reconciliar seu estado local.
        if ultimas_cotas is None:
            listagem = await self._estoque.listar_cotas_barraca(
                barraca_id=barraca_id,
                terminal_id=payload.terminal_id,
            )
            ultimas_cotas = listagem.cotas if listagem.sucesso else []

        return SincronizarOfflineResponse(
            resultados=resultados,
            cotas=[cota_result_para_response(c) for c in ultimas_cotas],
        )

    async def buscar_pedido(
        self,
        pedido_id: uuid.UUID,
        vendedor_id: uuid.UUID,
        barraca_id: uuid.UUID | None = None,
        is_admin: bool = False,
    ) -> Pedido:
        """Pedido do vendedor/barraca autenticado (404 se não existe, 403 se é de outro).

        As regras de acesso ficam no serviço, não no router: o contrato da camada
        diz que "toda a lógica de negócio fica aqui".
        """
        pedido = await self._repo.get_by_id(pedido_id)
        if pedido is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND, detail="Pedido não encontrado"
            )
        if not is_admin:
            if pedido.vendedor_id != vendedor_id:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Sem permissão")
            if barraca_id is not None and pedido.barraca_id != barraca_id:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Sem permissão")
        return pedido

    async def listar_pedidos(
        self,
        vendedor_id: uuid.UUID,
        limit: int = 20,
        offset: int = 0,
        barraca_id: uuid.UUID | None = None,
    ) -> tuple[int, list[Pedido]]:
        """Lista paginada dos pedidos do vendedor/barraca autenticado (o filtro vem do JWT)."""
        return await self._repo.list_by_vendedor(
            vendedor_id=vendedor_id,
            limit=limit,
            offset=offset,
            barraca_id=barraca_id,
        )

    async def listar_pedidos_por_barraca(
        self,
        barraca_id: uuid.UUID,
        limit: int = 20,
        offset: int = 0,
    ) -> tuple[int, list[Pedido]]:
        """Lista paginada de todos os pedidos de uma barraca (uso gerencial LOJA/ADMIN)."""
        return await self._repo.list_by_barraca(
            barraca_id=barraca_id,
            limit=limit,
            offset=offset,
        )

    async def cancelar_pedido(
        self,
        pedido_id: uuid.UUID,
        vendedor_id: uuid.UUID,
        barraca_id: uuid.UUID | None = None,
        is_admin: bool = False,
    ) -> Pedido:
        """Cancela um pedido e libera o estoque reservado via gRPC."""
        pedido = await self._repo.get_by_id(pedido_id)

        if pedido is None:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Pedido não encontrado")

        if not is_admin:
            if pedido.vendedor_id != vendedor_id:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Sem permissão")
            if barraca_id is not None and pedido.barraca_id != barraca_id:
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Sem permissão")

        if pedido.status == StatusPedido.CANCELADO:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="Pedido já cancelado")

        if pedido.terminal_id is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=(
                    "Vendas sincronizadas offline já tiveram a cota Escrow consumida "
                    "definitivamente e não suportam cancelamento via ReleaseReserva; "
                    "utilize a devolução de cota para saldo não vendido ou estorno manual"
                ),
            )

        # Libera estoque para cada item no tenant do pedido
        for item in pedido.itens:
            result = await self._estoque.release_reserva(
                item_id=item.item_id,
                quantidade=item.quantidade,
                pedido_id=pedido_id,
                barraca_id=pedido.barraca_id,
            )
            if not result.sucesso:
                logger.warning(
                    "Falha ao liberar reserva (item=%s pedido=%s): %s",
                    item.item_id,
                    pedido_id,
                    result.mensagem,
                )
                # Não bloqueia o cancelamento — registra e segue (débito: compensação futura)

        pedido = await self._repo.update_status(pedido, StatusPedido.CANCELADO)
        await self._db.commit()
        return pedido

    async def _release_all(
        self,
        reservas: list[tuple[uuid.UUID, int, uuid.UUID]],
        barraca_id: uuid.UUID | None = None,
    ) -> None:
        """Compensação: libera todas as reservas já feitas para um pedido que falhou.

        Best-effort **com visibilidade**: cada liberação é isolada (a falha de uma não
        impede as demais) e uma recusa do estoque vira log de ERROR com o item afetado.
        Estoque reservado para um pedido que não existe é o pior estado possível —
        precisa ser rastreável, não silencioso.
        """
        for item_id, quantidade, pedido_id in reservas:
            try:
                resultado = await self._estoque.release_reserva(
                    item_id=item_id,
                    quantidade=quantidade,
                    pedido_id=pedido_id,
                    barraca_id=barraca_id,
                )
            except Exception:
                logger.exception(
                    "Falha ao compensar a reserva (pedido=%s, item=%s) — "
                    "o estoque pode continuar reservado",
                    pedido_id,
                    item_id,
                )
                continue

            if not resultado.sucesso:
                logger.error(
                    "Compensação recusada pelo servico-estoque (pedido=%s, item=%s): %s — "
                    "reserva órfã a verificar",
                    pedido_id,
                    item_id,
                    resultado.mensagem,
                )


def _raise_for_reserva_status(reserva_status: StatusReserva, item_id: uuid.UUID) -> None:
    """Converte status de reserva gRPC em HTTPException apropriada."""
    if reserva_status == StatusReserva.ESTOQUE_INSUFICIENTE:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Estoque insuficiente para o item {item_id}",
        )
    elif reserva_status == StatusReserva.ESTOQUE_BLOQUEADO:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=f"Item {item_id} momentaneamente bloqueado, tente novamente",
            headers={"Retry-After": "1"},
        )
    elif reserva_status == StatusReserva.INDISPONIVEL:
        # Circuito aberto: a chamada nem saiu para a rede (issue #16).
        retry_after = str(max(1, int(round(settings.circuit_breaker_reset_segundos))))
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Serviço de estoque indisponível, tente novamente em instantes",
            headers={"Retry-After": retry_after},
        )
    else:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Erro ao comunicar com o serviço de estoque",
        )
