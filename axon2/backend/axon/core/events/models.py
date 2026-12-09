"""Журнал событий (К-11, ADR-0005).

Событийные сущности — диалог, сообщение, заявка, история статусов, ход ассистента —
не изменяются напрямую. Каждое изменение состояния записывается событием, а состояние
получается свёрткой событий.

Три требования исходного ТЗ закрываются этим механизмом, а не отдельным кодом:

* история переходов между статусами (п. 3.1.2) — это выборка событий заявки;
* повтор события не создаёт второго действия (п. 3.2.3) — отвергается уникальным
  индексом по паре «агрегат, версия»;
* восстановление состояния перед независимым прогоном (п. 6.1) — переигрывание журнала
  до нужной позиции.

Неизменяемость обеспечивается базой, а не соглашением: права на UPDATE и DELETE по таблице
отозваны, плюс триггер. И то и другое создаётся миграцией, потому что правило, которое
держится на внимательности разработчика, рано или поздно нарушается.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from django.db import IntegrityError, models, transaction


class AggregateType(models.TextChoices):
    DIALOG = "dialog", "Диалог"
    REQUEST = "request", "Заявка"
    ASSISTANT_TURN = "assistant_turn", "Ход ассистента"


class ConcurrencyError(RuntimeError):
    """Событие с таким номером версии агрегата уже записано.

    Возникает в двух случаях, и оба штатные:

    * повтор одного и того же события — тогда работу надо прекратить, результат уже есть
      (К-8, идемпотентность);
    * параллельная запись в тот же агрегат — тогда надо перечитать состояние и повторить
      решение. Для диалога такого случиться не должно: ходы одного диалога обрабатываются
      строго последовательно (ADR-0001), и срабатывание здесь означает дефект в очереди.
    """

    def __init__(self, aggregate_type: str, aggregate_id: Any, version: int) -> None:
        super().__init__(
            f"Событие {aggregate_type}:{aggregate_id} версии {version} уже существует"
        )
        self.aggregate_type = aggregate_type
        self.aggregate_id = aggregate_id
        self.version = version


@dataclass(frozen=True)
class NewEvent:
    """Событие, подготовленное к записи. Номер версии присваивает журнал."""

    event_type: str
    payload: dict[str, Any]
    actor: dict[str, Any]
    causation_id: uuid.UUID | None = None


class EventLog(models.Model):
    """Журнал событий. Только добавление."""

    id = models.BigAutoField(primary_key=True)
    organization = models.ForeignKey(
        "organizations.Organization", on_delete=models.PROTECT, related_name="+"
    )
    aggregate_type = models.CharField(max_length=32, choices=AggregateType.choices)
    aggregate_id = models.UUIDField()

    # Номер события в рамках агрегата, начиная с 1.
    # Для диалога это же число служит идентификатором события в канале реального
    # времени (К-4.1): клиент присылает Last-Event-ID, сервер отдаёт всё, что больше.
    # Поэтому номер обязан выдаваться в той же транзакции, что и запись, иначе
    # возможны дыры и перестановки.
    version = models.PositiveIntegerField()

    event_type = models.CharField(max_length=64)
    payload = models.JSONField(default=dict)
    occurred_at = models.DateTimeField(auto_now_add=True)

    # Кто вызвал событие: клиент, сотрудник, ассистент, система.
    actor = models.JSONField(default=dict)

    # Ход или запрос, вызвавший событие. Нужен для разбора инцидентов и для
    # связи записей проверки с ходом.
    causation_id = models.UUIDField(null=True, blank=True)

    class Meta:
        db_table = "event_log"
        constraints = [
            models.UniqueConstraint(
                fields=["aggregate_id", "version"], name="event_log_aggregate_version_uq"
            ),
            models.CheckConstraint(
                condition=models.Q(version__gte=1), name="event_log_version_positive"
            ),
        ]
        indexes = [
            models.Index(fields=["organization", "aggregate_type", "occurred_at"]),
            models.Index(fields=["causation_id"]),
        ]
        ordering = ["aggregate_id", "version"]

    def __str__(self) -> str:
        return f"{self.aggregate_type}:{self.aggregate_id}#{self.version} {self.event_type}"


def current_version(aggregate_id: uuid.UUID) -> int:
    """Номер последнего события агрегата. Ноль, если агрегата ещё нет."""
    last = (
        EventLog.objects.filter(aggregate_id=aggregate_id)
        .order_by("-version")
        .values_list("version", flat=True)
        .first()
    )
    return last or 0


@transaction.atomic
def append(
    *,
    organization_id: Any,
    aggregate_type: str,
    aggregate_id: uuid.UUID,
    expected_version: int,
    events: Sequence[NewEvent],
) -> list[EventLog]:
    """Дописать события в журнал с оптимистической блокировкой.

    `expected_version` — номер, который записывающий считает текущим. Если за это время
    агрегат изменился, уникальный индекс отвергнет запись, и мы поднимем ConcurrencyError.
    Проверка делается базой, а не предварительным чтением: между чтением и записью
    всегда есть окно, а уникальный индекс окна не оставляет.

    Возвращает записанные события в порядке их номеров.
    """
    if not events:
        return []

    rows = [
        EventLog(
            organization_id=organization_id,
            aggregate_type=aggregate_type,
            aggregate_id=aggregate_id,
            version=expected_version + offset,
            event_type=event.event_type,
            payload=event.payload,
            actor=event.actor,
            causation_id=event.causation_id,
        )
        for offset, event in enumerate(events, start=1)
    ]

    try:
        EventLog.objects.bulk_create(rows)
    except IntegrityError as exc:
        raise ConcurrencyError(aggregate_type, aggregate_id, expected_version + 1) from exc

    return rows


def load(aggregate_id: uuid.UUID, *, after_version: int = 0) -> Iterable[EventLog]:
    """События агрегата по возрастанию версии.

    `after_version` позволяет догрузить хвост поверх снимка состояния, а для канала
    реального времени — отдать всё, что клиент пропустил во время обрыва связи (К-4.1).
    """
    return (
        EventLog.objects.filter(aggregate_id=aggregate_id, version__gt=after_version)
        .order_by("version")
        .iterator()
    )
