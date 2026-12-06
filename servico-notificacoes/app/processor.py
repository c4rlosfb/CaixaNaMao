"""Processador de eventos SQS — validação, idempotência, regras de alerta e métricas.

Fluxo garantido por mensagem (at-least-once seguro):
1. Parse do JSON + validação do envelope Pydantic (`PedidoCriado` / `EstoqueAtualizado`);
   - Payload malformado ou schema inválido -> `POISON_PILL` (não deleta da fila;
     o SQS encaminha para a DLQ após `maxReceiveCount`).
2. Restauração de `correlation_id` e `request_id` (ADR-006) no `correlation_scope`.
3. Deduplicação por `event_id` (`IdempotencyStore`):
   - Se já processado -> `DUPLICADO` (ACK/delete seguro sem reenviar notificação).
4. Transformação em `Notificacao` com regras de domínio (alerta de estoque baixo
   e alerta crítico de estoque esgotado).
5. Despacho para todos os canais configurados:
   - Falha transitória -> `ERRO_TRANSITORIO` (não marca processado, não deleta da fila;
     SQS reentrega após `VisibilityTimeout` e move para DLQ se persistir).
6. Marca `event_id` como processado e retorna `PROCESSADO` (ACK/delete na fila).
"""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from pydantic import ValidationError

from app.channels import NotificationChannel
from app.idempotency import IdempotencyStore
from app.schemas import (
    EstoqueAtualizadoEvent,
    Notificacao,
    PedidoCriadoEvent,
    SeveridadeNotificacao,
    TipoNotificacao,
)
from app.telemetry import correlation_scope, validar_uuid

logger = logging.getLogger(__name__)


class ResultadoProcessamento(str, Enum):
    PROCESSADO = "PROCESSADO"
    DUPLICADO = "DUPLICADO"
    POISON_PILL = "POISON_PILL"
    ERRO_TRANSITORIO = "ERRO_TRANSITORIO"


@dataclass
class MetricasFila:
    recebidas: int = 0
    processadas: int = 0
    duplicadas: int = 0
    poison_pills: int = 0
    erros_transitorios: int = 0
    alertas_estoque_baixo: int = 0
    alertas_estoque_esgotado: int = 0
    ultimo_evento_em: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "recebidas": self.recebidas,
            "processadas": self.processadas,
            "duplicadas": self.duplicadas,
            "poison_pills": self.poison_pills,
            "erros_transitorios": self.erros_transitorios,
            "alertas_estoque_baixo": self.alertas_estoque_baixo,
            "alertas_estoque_esgotado": self.alertas_estoque_esgotado,
            "ultimo_evento_em": self.ultimo_evento_em,
        }


@dataclass
class MetricasServico:
    por_fila: dict[str, MetricasFila] = field(default_factory=dict)

    def obter(self, fila: str) -> MetricasFila:
        if fila not in self.por_fila:
            self.por_fila[fila] = MetricasFila()
        return self.por_fila[fila]

    def resumo(self) -> dict[str, Any]:
        totais = MetricasFila()
        for m in self.por_fila.values():
            totais.recebidas += m.recebidas
            totais.processadas += m.processadas
            totais.duplicadas += m.duplicadas
            totais.poison_pills += m.poison_pills
            totais.erros_transitorios += m.erros_transitorios
            totais.alertas_estoque_baixo += m.alertas_estoque_baixo
            totais.alertas_estoque_esgotado += m.alertas_estoque_esgotado
            if m.ultimo_evento_em and (
                totais.ultimo_evento_em is None or m.ultimo_evento_em > totais.ultimo_evento_em
            ):
                totais.ultimo_evento_em = m.ultimo_evento_em

        return {
            "totais": totais.to_dict(),
            "filas": {nome: metrica.to_dict() for nome, metrica in self.por_fila.items()},
        }


def _extrair_attr_sqs(message: dict[str, Any], nome: str) -> str | None:
    attrs = message.get("MessageAttributes") or {}
    entry = attrs.get(nome)
    if isinstance(entry, dict):
        valor = entry.get("StringValue")
        return str(valor) if valor else None
    return None


class EventProcessor:
    """Processa mensagens SQS brutas em notificações idempotentes e correlacionadas."""

    def __init__(
        self,
        *,
        idempotency: IdempotencyStore,
        channels: Sequence[NotificationChannel],
        limiar_estoque_baixo: int = 3,
        idempotency_processing_ttl_segundos: int = 30,
        idempotency_ttl_segundos: int = 345600,
        metricas: MetricasServico | None = None,
    ) -> None:
        self._idempotency = idempotency
        self._channels = list(channels)
        self._limiar_estoque_baixo = limiar_estoque_baixo
        self._processing_ttl = idempotency_processing_ttl_segundos
        self._idempotency_ttl = idempotency_ttl_segundos
        self.metricas = metricas or MetricasServico()

    async def processar_mensagem(
        self,
        *,
        fila: str,
        mensagem_sqs: dict[str, Any],
    ) -> ResultadoProcessamento:
        """Processa uma única mensagem recebida do SQS.

        Retorna o desfecho para que o consumidor decida sobre o ACK (`delete_message`):
        - `PROCESSADO` / `DUPLICADO` -> consumidor DEVE deletar da fila;
        - `POISON_PILL` / `ERRO_TRANSITORIO` -> consumidor NÃO deleta (retry / DLQ).
        """
        m = self.metricas.obter(fila)
        m.recebidas += 1
        message_id = str(mensagem_sqs.get("MessageId") or "sem-id")
        body_raw = mensagem_sqs.get("Body")

        attr_corr = _extrair_attr_sqs(mensagem_sqs, "correlation_id")
        attr_req = _extrair_attr_sqs(mensagem_sqs, "request_id")

        if not isinstance(body_raw, str):
            m.poison_pills += 1
            with correlation_scope(correlation_id=attr_corr, request_id=attr_req):
                logger.error(
                    "Mensagem SQS inválida (Body ausente ou não textual): message_id=%s fila=%s",
                    message_id,
                    fila,
                )
            return ResultadoProcessamento.POISON_PILL

        try:
            bruto = json.loads(body_raw)
        except json.JSONDecodeError as exc:
            m.poison_pills += 1
            with correlation_scope(correlation_id=attr_corr, request_id=attr_req):
                logger.error(
                    "JSON malformado na mensagem SQS (encaminhamento para DLQ): "
                    "message_id=%s fila=%s erro=%s",
                    message_id,
                    fila,
                    exc,
                )
            return ResultadoProcessamento.POISON_PILL

        if not isinstance(bruto, dict):
            m.poison_pills += 1
            with correlation_scope(correlation_id=attr_corr, request_id=attr_req):
                logger.error(
                    "Envelope SQS não é um objeto JSON: message_id=%s fila=%s",
                    message_id,
                    fila,
                )
            return ResultadoProcessamento.POISON_PILL

        corr_raw = validar_uuid(bruto.get("correlation_id")) or validar_uuid(attr_corr)
        req_raw = validar_uuid(bruto.get("request_id")) or validar_uuid(attr_req)

        with correlation_scope(correlation_id=corr_raw, request_id=req_raw) as (corr_id, req_id):
            evento = self._validar_evento(bruto=bruto, message_id=message_id, fila=fila)
            if evento is None:
                m.poison_pills += 1
                return ResultadoProcessamento.POISON_PILL

            claim_token = str(uuid.uuid4())
            adquirido = await self._idempotency.adquirir_processamento(
                evento.event_id,
                claim_token,
                ttl_segundos=self._processing_ttl,
            )
            if not adquirido:
                m.duplicadas += 1
                logger.info(
                    "Evento SQS duplicado ou já em processamento ignorado (idempotência atômica): "
                    "event_id=%s fila=%s",
                    evento.event_id,
                    fila,
                )
                return ResultadoProcessamento.DUPLICADO

            notificacao = self._construir_notificacao(
                evento=evento,
                fila=fila,
                correlation_id=corr_id,
                request_id=req_id,
            )

            try:
                for canal in self._channels:
                    await canal.enviar(notificacao)
            except Exception as exc:  # noqa: BLE001 - erro transitório libera claim e preserva retry SQS
                await self._idempotency.liberar_processamento(evento.event_id, claim_token)
                m.erros_transitorios += 1
                logger.error(
                    "Falha transitória ao despachar notificação (event_id=%s fila=%s): %s — "
                    "claim liberado e mensagem mantida na fila para retry/DLQ",
                    evento.event_id,
                    fila,
                    exc,
                )
                return ResultadoProcessamento.ERRO_TRANSITORIO

            await self._idempotency.confirmar_processado(
                evento.event_id,
                claim_token,
                ttl_segundos=self._idempotency_ttl,
            )
            m.processadas += 1
            if notificacao.tipo == TipoNotificacao.ALERTA_ESTOQUE_BAIXO:
                m.alertas_estoque_baixo += 1
            elif notificacao.tipo == TipoNotificacao.ALERTA_ESTOQUE_ESGOTADO:
                m.alertas_estoque_esgotado += 1
            m.ultimo_evento_em = datetime.now(timezone.utc).isoformat()
            return ResultadoProcessamento.PROCESSADO

    def _validar_evento(
        self,
        *,
        bruto: dict[str, Any],
        message_id: str,
        fila: str,
    ) -> PedidoCriadoEvent | EstoqueAtualizadoEvent | None:
        try:
            if bruto.get("event_type") == "PedidoCriado":
                return PedidoCriadoEvent.model_validate(bruto)
            if bruto.get("evento") == "EstoqueAtualizado":
                return EstoqueAtualizadoEvent.model_validate(bruto)
        except ValidationError as exc:
            logger.error(
                "Contrato de evento SQS inválido (poison pill -> DLQ): "
                "message_id=%s fila=%s erros=%s",
                message_id,
                fila,
                exc.errors(),
            )
            return None

        logger.error(
            "Tipo de evento SQS desconhecido (poison pill -> DLQ): "
            "message_id=%s fila=%s event_type=%r evento=%r",
            message_id,
            fila,
            bruto.get("event_type"),
            bruto.get("evento"),
        )
        return None

    def _construir_notificacao(
        self,
        *,
        evento: PedidoCriadoEvent | EstoqueAtualizadoEvent,
        fila: str,
        correlation_id: str,
        request_id: str,
    ) -> Notificacao:
        if isinstance(evento, PedidoCriadoEvent):
            payload = evento.payload
            qtd_unidades = sum(i.quantidade for i in payload.itens)
            pedido_curto = str(payload.pedido_id)[:8]
            return Notificacao(
                event_id=evento.event_id,
                fila_origem=fila,
                tipo=TipoNotificacao.CONFIRMACAO_PEDIDO,
                severidade=SeveridadeNotificacao.INFO,
                titulo=f"Pedido #{pedido_curto} confirmado",
                mensagem=(
                    f"Pedido {payload.pedido_id} confirmado no valor de R$ {payload.total:.2f} "
                    f"({len(payload.itens)} item(ns), {qtd_unidades} unidade(s))."
                ),
                correlation_id=correlation_id,
                request_id=request_id,
                detalhes={
                    "pedido_id": str(payload.pedido_id),
                    "vendedor_id": str(payload.vendedor_id),
                    "total": f"{payload.total:.2f}",
                    "quantidade_itens": len(payload.itens),
                    "quantidade_unidades": qtd_unidades,
                },
            )

        # EstoqueAtualizadoEvent -> aplica regras de alerta de estoque baixo / esgotado
        item_curto = str(evento.item_id)[:8]
        if evento.quantidade_disponivel == 0:
            tipo = TipoNotificacao.ALERTA_ESTOQUE_ESGOTADO
            severidade = SeveridadeNotificacao.CRITICAL
            titulo = f"Estoque ESGOTADO — item {item_curto}"
            mensagem = (
                f"Item {evento.item_id} atingiu saldo 0 disponível após "
                f"{evento.tipo_movimentacao} (pedido {evento.pedido_id}, "
                f"reservado={evento.quantidade_reservada}). Reposição urgente."
            )
        elif evento.quantidade_disponivel <= self._limiar_estoque_baixo:
            tipo = TipoNotificacao.ALERTA_ESTOQUE_BAIXO
            severidade = SeveridadeNotificacao.WARNING
            titulo = f"Estoque baixo — item {item_curto}"
            mensagem = (
                f"Item {evento.item_id} com apenas {evento.quantidade_disponivel} unidade(s) "
                f"disponível(is) após {evento.tipo_movimentacao} (limiar={self._limiar_estoque_baixo})."
            )
        else:
            tipo = TipoNotificacao.ATUALIZACAO_ESTOQUE
            severidade = SeveridadeNotificacao.INFO
            titulo = f"Estoque atualizado — item {item_curto}"
            mensagem = (
                f"Movimentação {evento.tipo_movimentacao} de {evento.quantidade} unidade(s) "
                f"no item {evento.item_id} (disponível={evento.quantidade_disponivel}, "
                f"reservado={evento.quantidade_reservada})."
            )

        return Notificacao(
            event_id=evento.event_id,
            fila_origem=fila,
            tipo=tipo,
            severidade=severidade,
            titulo=titulo,
            mensagem=mensagem,
            correlation_id=correlation_id,
            request_id=request_id,
            detalhes={
                "item_id": str(evento.item_id),
                "pedido_id": str(evento.pedido_id),
                "tipo_movimentacao": evento.tipo_movimentacao,
                "quantidade": evento.quantidade,
                "quantidade_disponivel": evento.quantidade_disponivel,
                "quantidade_reservada": evento.quantidade_reservada,
            },
        )
