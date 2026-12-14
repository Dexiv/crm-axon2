"""Постановка хода в очередь и смена его состояния (К-4, задачи R4-30-01/03).

ПОЧЕМУ ЭТОТ МОДУЛЬ НЕ ЗНАЕТ НИ ПОСТАВЩИКА, НИ ОРКЕСТРАТОРА. Критерий 60.7
требует, чтобы ни один HTTP-обработчик не вызывал модель: все вызовы идут через
очередь (АИ-3). Обработчик чата обращается сюда, поэтому отсюда до поставщика не
должно быть пути даже косвенного — иначе достаточно одной строки `provider.generate`
в чужом модуле, чтобы вызов модели оказался внутри запроса.

Задача ставится **по имени**, а не импортом функции воркера. Так требование
становится проверяемым: контракт зависимостей запрещает `api` импортировать
`providers`, и сделай этот модуль импорт оркестратора, сборка покраснела бы.
Запрет держится линтером, а не внимательностью.

Повтор доставки события не создаёт второго хода (К-4 п. 1). Защиты две:
уникальный индекс по паре «диалог и входящее сообщение» в базе и возврат уже
существующего хода здесь. Индекс — настоящая преграда, код — вежливый ответ.
"""

from __future__ import annotations

import logging
import uuid
from datetime import timedelta

from celery import current_app
from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from axon.assistant.models import AssistantTurn
from axon.core.references import ensure_belongs
from axon.core.tenancy import require_current_organization_id

logger = logging.getLogger(__name__)

#: Имя задачи воркера. Строкой, а не импортом: см. пояснение в начале модуля.
ЗАДАЧА_ХОДА = "axon.workers.assistant.run_turn"


class TurnNotRunnable(RuntimeError):
    """Ход нельзя исполнять: он уже исполняется, завершён или отброшен."""


def enqueue_turn(
    *,
    dialog_id: uuid.UUID | str,
    inbound_message_id: uuid.UUID | str,
    profile_version_id: uuid.UUID | str,
) -> AssistantTurn:
    """Поставить ход ассистента в очередь.

    Возвращает уже существующий ход, если это повторная доставка того же
    входящего сообщения: второй ход на одно сообщение означал бы второй ответ
    клиенту и, возможно, вторую предметную операцию (ТЗ 3.2.3).

    Задача уходит в очередь **после фиксации транзакции**. Иначе воркер, забрав
    её мгновенно, не нашёл бы в базе ни хода, ни самого сообщения: они ещё не
    зафиксированы, и для чужого соединения их не существует.
    """
    организация = require_current_organization_id()
    # Версия профиля обязана принадлежать этой организации: ход идёт по ней, и
    # чужая означала бы разговор по чужой настройке (АИ-6, журнал Р-24).
    ensure_belongs(
        "profile_version", profile_version_id, field="/profile_version_id"
    )

    срок = timezone.now() + timedelta(
        seconds=settings.ASSISTANT_TURN_DEADLINE_SECONDS
    )
    try:
        with transaction.atomic():
            ход, создан = AssistantTurn.objects.get_or_create(
                dialog_id=dialog_id,
                inbound_message_id=inbound_message_id,
                defaults={
                    "profile_version_id": profile_version_id,
                    "deadline_at": срок,
                },
            )
    except IntegrityError:
        # Два одновременных первых обращения: `get_or_create` на несуществующей
        # строке не блокирует ничего, и проверку проходят оба. Индекс отсекает
        # второго — и это не ошибка, а норма повторной доставки.
        ход, создан = (
            AssistantTurn.objects.get(
                dialog_id=dialog_id, inbound_message_id=inbound_message_id
            ),
            False,
        )

    if создан:
        # `on_commit` обязателен: см. пояснение в докстринге.
        transaction.on_commit(
            lambda: current_app.send_task(
                ЗАДАЧА_ХОДА,
                kwargs={"turn_id": str(ход.id), "organization_id": str(организация)},
                queue="assistant",
            )
        )
    else:
        logger.info(
            "Повторная доставка сообщения %s: ход %s уже существует",
            inbound_message_id,
            ход.id,
        )
    return ход


def claim_turn(turn_id: uuid.UUID | str) -> AssistantTurn:
    """Перевести ход в исполнение. Повторная доставка задачи сюда не проходит.

    Блокировка строки обязательна: задача может быть доставлена дважды (очередь
    подтверждает выполнение после работы, ADR-0001), и два воркера, взявшиеся за
    один ход, дали бы клиенту два ответа.
    """
    with transaction.atomic():
        try:
            ход = AssistantTurn.objects.select_for_update().get(pk=turn_id)
        except AssistantTurn.DoesNotExist as отказ:
            # Хода нет в этой организации. Причины две и обе штатные: задача
            # пережила ход (очередь доставляет и после чистки) либо организация
            # в задаче не та. Для воркера это «нечего исполнять», а не сбой:
            # необработанное исключение здесь означало бы трейсбек в журнале на
            # каждую потерянную задачу и повтор без шанса на успех (ISO-17).
            #
            # Сообщение не различает «нет вовсе» и «есть у соседа» намеренно:
            # различие само по себе было бы ответом на вопрос о чужих данных.
            raise TurnNotRunnable(
                f"Ход {turn_id} не найден в этой организации"
            ) from отказ
        if ход.state != AssistantTurn.State.QUEUED:
            raise TurnNotRunnable(
                f"Ход {ход.id} в состоянии {ход.state}: повторное исполнение "
                f"создало бы второй ответ на одно сообщение"
            )
        ход.state = AssistantTurn.State.RUNNING
        ход.started_at = timezone.now()
        ход.save(update_fields=["state", "started_at"])
        return ход


def finish_turn(
    ход: AssistantTurn,
    *,
    state: str,
    outbound_message_id: uuid.UUID | None = None,
    handoff_reason: str = "",
    error_code: str = "",
) -> AssistantTurn:
    """Завершить ход. Поля исхода пишутся одной записью вместе с состоянием."""
    ход.state = state
    ход.finished_at = timezone.now()
    ход.outbound_message_id = outbound_message_id
    ход.handoff_reason = handoff_reason
    ход.error_code = error_code
    ход.save(
        update_fields=[
            "state",
            "finished_at",
            "outbound_message_id",
            "handoff_reason",
            "error_code",
        ]
    )
    return ход


def seconds_left(ход: AssistantTurn) -> float:
    """Сколько секунд осталось от бюджета хода. Ноль, если срок вышел.

    Поставщику передаётся именно остаток, а не константа: иначе два исправления
    ответа гарантированно выводят ход за шестьдесят секунд (К-4 п. 2).
    """
    остаток = (ход.deadline_at - timezone.now()).total_seconds()
    return max(0.0, остаток)
