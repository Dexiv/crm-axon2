"""Журнал событий (К-11, ADR-0005).

Событийные сущности — диалог, сообщение, заявка, история статусов, ход ассистента —
не изменяются напрямую: каждое изменение состояния записывается событием, а состояние
получается свёрткой.

Три требования ТЗ закрываются механизмом, а не отдельным кодом: история переходов
(п. 3.1.2) — это выборка событий заявки; повтор события не создаёт второго действия
(п. 3.2.3) — отвергается уникальным индексом; восстановление состояния перед прогоном
(п. 6.1) — переигрывание журнала.

Журнал тенантный. Это не формальность: без фильтра по организации чужой идентификатор
агрегата, попавший в адрес канала реального времени, дал бы и чтение, и запись в чужой
диалог. Поэтому организация входит в уникальный индекс и во все выборки.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Iterator, Sequence

from django.db import IntegrityError, models, transaction

from axon.core.tenancy import (
    TenantModel,
    TenantQuerySet,
    in_system_scope,
    organization_id_for_write,
)

VERSION_CONSTRAINT = "event_log_org_aggregate_version_uq"

# Подписчики на запись событий. Нужны проекциям, чтобы обновляться в той же
# транзакции, что и журнал. Направление зависимостей при этом сохраняется:
# ядро не знает, кто подписан, подписчик приходит сам (матрица ADR-0005).
_listeners: list[Any] = []


def subscribe(listener) -> None:
    """Подписаться на записанные события.

    Подписчик вызывается внутри транзакции записи. Если он падает, падает и
    запись события — это сознательно: проекция, молча отставшая от журнала,
    хуже, чем отказ операции.
    """
    if listener not in _listeners:
        _listeners.append(listener)


class AggregateType(models.TextChoices):
    DIALOG = "dialog", "Диалог"
    REQUEST = "request", "Заявка"
    ASSISTANT_TURN = "assistant_turn", "Ход ассистента"


class AggregateTypeMismatch(RuntimeError):
    """Запись событий одного вида агрегата в агрегат другого вида.

    Ошибка программиста, а не пользователя: вид агрегата выбирает серверный код, а
    не запрос. Идентификатор из адреса сюда дойти не может — команда к агрегату
    чужого вида увидит его пустым и откажет раньше. Поэтому ошибка не отображается
    в код К-10 и уходит общей внутренней ошибкой, попадая в журнал целиком.
    """


class ConcurrencyError(RuntimeError):
    """Номер версии агрегата уже занят.

    Два штатных случая, и вызывающий обязан их различать:

    * `is_replay` — записано ровно то же событие (тот же тип и та же причина). Значит
      работа уже сделана, надо прекратить и вернуть прежний результат (К-8);
    * иначе — номер занял другой ход, надо перечитать состояние и принять решение
      заново. Для диалога этого случиться не должно: ходы обрабатываются строго
      последовательно (ADR-0001), и срабатывание здесь означает дефект в очереди.
    """

    def __init__(self, aggregate_id: Any, version: int, *, is_replay: bool) -> None:
        super().__init__(
            f"Событие {aggregate_id} версии {version} уже существует"
            + (" (повтор того же события)" if is_replay else "")
        )
        self.aggregate_id = aggregate_id
        self.version = version
        self.is_replay = is_replay


class VersionGap(RuntimeError):
    """Ожидаемая версия не совпала с фактической.

    Запись с пропуском номеров запрещена: номер события диалога служит
    идентификатором в канале реального времени (К-4.1), и дыры в нумерации сломали
    бы догон пропущенных сообщений по `Last-Event-ID`.
    """


def _check_payload(value: Any, where: str) -> None:
    """Запретить типы, которые нельзя записать в журнал без потерь.

    `Decimal` и `datetime` после обхода через JSON вернутся как `float` и строка.
    Для денег это прямое нарушение АИ-8. Поэтому правило для событий: деньги —
    целым числом минимальных единиц плюс код валюты, время — строкой ISO-8601 со
    смещением (АИ-9).
    """
    if isinstance(value, (Decimal, datetime, date)):
        raise TypeError(
            f"{where}: тип {type(value).__name__} в событии запрещён. "
            f"Деньги — целым числом минимальных единиц и кодом валюты (АИ-8), "
            f"время — строкой ISO-8601 со смещением (АИ-9)."
        )
    if isinstance(value, float):
        raise TypeError(f"{where}: число с плавающей точкой в событии запрещено (АИ-8)")
    if isinstance(value, dict):
        for key, item in value.items():
            _check_payload(item, f"{where}.{key}")
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            _check_payload(item, f"{where}[{index}]")


@dataclass(frozen=True)
class NewEvent:
    """Событие, подготовленное к записи. Номер версии присваивает журнал."""

    event_type: str
    payload: dict[str, Any] = field(default_factory=dict)
    actor: dict[str, Any] = field(default_factory=dict)
    causation_id: uuid.UUID | None = None

    def __post_init__(self) -> None:
        _check_payload(self.payload, "payload")
        _check_payload(self.actor, "actor")


class EventLogQuerySet(TenantQuerySet):
    def update(self, **kwargs):
        raise NotImplementedError("Журнал событий только дописывается (К-11 п. 1)")

    def delete(self):
        raise NotImplementedError("Журнал событий только дописывается (К-11 п. 1)")


class EventLogManager(models.Manager.from_queryset(EventLogQuerySet)):
    def get_queryset(self) -> EventLogQuerySet:
        return super().get_queryset().for_current_tenant()


class EventLog(TenantModel):
    """Журнал событий. Только добавление.

    Неизменяемость держится на трёх уровнях: права базы и триггер (миграция), запрет в
    наборе записей и запрет в `save`/`delete`. Последние два нужны, чтобы нарушение
    ловилось в тестах, а не в продуктиве.
    """

    id = models.BigAutoField(primary_key=True)
    aggregate_type = models.CharField(max_length=32, choices=AggregateType.choices)
    aggregate_id = models.UUIDField()
    version = models.PositiveIntegerField()
    event_type = models.CharField(max_length=64)
    payload = models.JSONField(default=dict)
    occurred_at = models.DateTimeField(auto_now_add=True)
    actor = models.JSONField(default=dict)
    causation_id = models.UUIDField(null=True, blank=True)

    objects = EventLogManager()
    all_objects = models.Manager.from_queryset(EventLogQuerySet)()

    class Meta(TenantModel.Meta):
        abstract = False
        db_table = "event_log"
        constraints = [
            # Организация входит в индекс: иначе запись с чужим идентификатором
            # агрегата конфликтовала бы с чужой нумерацией и выдавала существование
            # чужого агрегата по коду ответа.
            models.UniqueConstraint(
                fields=["organization", "aggregate_id", "version"],
                name=VERSION_CONSTRAINT,
            ),
            models.CheckConstraint(
                condition=models.Q(version__gte=1), name="event_log_version_positive"
            ),
            models.CheckConstraint(
                condition=models.Q(aggregate_type__in=AggregateType.values),
                name="event_log_aggregate_type_valid",
            ),
        ]
        # Индекс выше полностью покрывает выборку событий агрегата и хвоста
        # `version > N` для канала реального времени. Других индексов на горячей
        # таблице дописывания не заводим до появления экрана, который их потребует.
        indexes = [
            models.Index(
                fields=["causation_id"],
                name="event_log_causation_ix",
                condition=models.Q(causation_id__isnull=False),
            )
        ]

    def __str__(self) -> str:
        return f"{self.aggregate_type}:{self.aggregate_id}#{self.version} {self.event_type}"

    def save(self, *args, **kwargs):
        if self.pk is not None:
            raise NotImplementedError("Запись журнала не изменяется (К-11 п. 1)")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise NotImplementedError("Запись журнала не удаляется (К-11 п. 1)")


def _is_version_conflict(exc: IntegrityError) -> bool:
    """Отличить конфликт версий от любой другой ошибки целостности.

    Без этой проверки нарушение внешнего ключа или условия `version >= 1` выглядело бы
    как «событие уже записано», и вызывающий молча потерял бы работу.
    """
    diag = getattr(getattr(exc, "__cause__", None), "diag", None)
    name = getattr(diag, "constraint_name", None)
    if name:
        return name == VERSION_CONSTRAINT
    return VERSION_CONSTRAINT in str(exc)


def current_version(aggregate_type: str, aggregate_id: uuid.UUID) -> int:
    """Номер последнего события агрегата в текущей организации. Ноль, если его нет.

    Тип агрегата входит в условие, а не только идентификатор. Без него журнал — это
    одно пространство идентификаторов на все виды агрегатов: `Dialog.load()` с
    идентификатором заявки возвращал бы её события и падал на незнакомом типе, а
    `append` с чужим типом молча дописывал бы события диалога в заявку.
    """
    last = (
        EventLog.objects.filter(
            aggregate_type=aggregate_type, aggregate_id=aggregate_id
        )
        .order_by("-version")
        .values_list("version", flat=True)
        .first()
    )
    return last or 0


@transaction.atomic
def append(
    *,
    aggregate_type: str,
    aggregate_id: uuid.UUID,
    expected_version: int,
    events: Sequence[NewEvent],
) -> list[EventLog]:
    """Дописать события с оптимистической блокировкой.

    Организация берётся из контекста, а не из аргументов (АИ-10): иначе вызывающий мог
    бы записать событие в чужую организацию, передав её идентификатор параметром.

    `expected_version` — номер, который записывающий считает текущим. Расхождение с
    фактическим даёт `VersionGap`; занятый номер — `ConcurrencyError`. Проверку
    занятости делает база уникальным индексом, а не предварительное чтение: между
    чтением и записью всегда есть окно, у индекса окна нет.
    """
    if expected_version < 0:
        raise ValueError("expected_version не может быть отрицательным")
    if not events:
        return []

    organization_id = organization_id_for_write()

    # Один идентификатор не может принадлежать двум видам агрегатов. Без этой
    # проверки события диалога дописались бы в заявку: тип в условии нумерации уже
    # есть, поэтому версия чужого вида считалась бы нулевой, и запись упёрлась бы
    # в уникальный индекс, сообщив о конфликте версий вместо путаницы агрегатов.
    foreign_type = (
        EventLog.objects.filter(aggregate_id=aggregate_id)
        .exclude(aggregate_type=aggregate_type)
        .values_list("aggregate_type", flat=True)
        .first()
    )
    if foreign_type is not None:
        raise AggregateTypeMismatch(
            f"Агрегат {aggregate_id} уже имеет тип {foreign_type!r}, "
            f"запись событий типа {aggregate_type!r} в него запрещена"
        )

    # Дыры в нумерации запрещены (К-11 п. 3): номер служит идентификатором события
    # в канале реального времени. Проверка дешёвая, индекс уже есть.
    actual = current_version(aggregate_type, aggregate_id)
    if actual != expected_version:
        raise VersionGap(
            f"Агрегат {aggregate_id}: ожидалась версия {expected_version}, "
            f"фактическая {actual}"
        )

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
        if not _is_version_conflict(exc):
            raise
        first = events[0]
        existing = EventLog.objects.filter(
            aggregate_type=aggregate_type,
            aggregate_id=aggregate_id,
            version=expected_version + 1,
        ).first()
        is_replay = bool(
            existing
            and existing.event_type == first.event_type
            and existing.causation_id == first.causation_id
        )
        raise ConcurrencyError(
            aggregate_id, expected_version + 1, is_replay=is_replay
        ) from exc

    for listener in _listeners:
        listener(rows)

    return rows


def load(
    aggregate_type: str,
    aggregate_id: uuid.UUID,
    *,
    after_version: int = 0,
    limit: int = 1000,
) -> list[EventLog]:
    """События агрегата по возрастанию версии, не более `limit` штук.

    Тип агрегата обязателен: см. пояснение в `current_version`. Идентификатор,
    пришедший из адреса, не говорит о виде агрегата ничего, поэтому выборка только
    по нему смешивает виды.

    Возвращает список, а не генератор: ленивый курсор, оставленный недочитанным в
    потоке канала реального времени, повис бы на стороне базы, а в асинхронном
    обработчике синхронный обход вообще невозможен.
    """
    return list(
        EventLog.objects.filter(
            aggregate_type=aggregate_type,
            aggregate_id=aggregate_id,
            version__gt=after_version,
        ).order_by("version")[:limit]
    )


def replay(aggregate_type: str, *, chunk: int = 2000) -> Iterator[EventLog]:
    """Полный обход журнала для перестроения проекций (К-11 п. 4).

    Вызывается только из `system_scope`: перестроение идёт поверх всех организаций.
    """
    if not in_system_scope():
        raise RuntimeError("replay() вызывается только внутри system_scope()")
    # инвариант АИ-10: разрешено, перестроение проекций поверх всех организаций
    queryset = EventLog.all_objects.filter(aggregate_type=aggregate_type).order_by("id")
    return queryset.iterator(chunk_size=chunk)
