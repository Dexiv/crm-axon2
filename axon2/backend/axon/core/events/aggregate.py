"""Основа событийного агрегата (К-11, ADR-0005).

Агрегат не хранит состояние в таблице: он восстанавливается свёрткой своих событий
и порождает новые. Запись идёт одной пачкой с проверкой ожидаемой версии, поэтому
повтор одного события не создаёт второго действия (ТЗ 3.2.3), а поздний результат
после таймаута не перезаписывает чужую работу (К-4 п. 3).

Схема работы:

    dialog = Dialog.load(dialog_id)      # свёртка событий
    dialog.take_over(user_id=...)        # команда: проверяет правила, копит событие
    dialog.commit()                      # запись пачкой с проверкой версии

Команда либо порождает событие, либо отказывает исключением. Состояние меняется
только в `_apply`, и только из события — поэтому восстановление из журнала даёт
ровно то же состояние, что и живая работа.
"""

from __future__ import annotations

import uuid
from typing import Any, ClassVar, Self

from axon.core.events.models import EventLog, NewEvent, append, load


class DomainError(RuntimeError):
    """Команда отклонена правилами предметной области."""


class AggregateNotFound(DomainError):
    """Команда отдана агрегату, которого нет в текущей организации.

    Отдельный тип, а не просто `DomainError`, потому что наружу это другой ответ:
    «не найдено» (404), а не «невозможно в текущем состоянии» (409). Чужой агрегат
    загружается пустым — ровно как несуществующий, — и 409 сообщил бы клиенту, что
    объект всё-таки есть. Это и есть утечка, которую запрещают К-10 и ADR-0021.
    """


class UnknownEvent(RuntimeError):
    """В журнале событие, которого агрегат не знает.

    Значит журнал новее кода: событие добавили, а обработчик забыли. Падаем,
    а не пропускаем молча — иначе свёртка даст неполное состояние, и ошибка
    всплывёт далеко от причины.
    """


class Aggregate:
    aggregate_type: ClassVar[str]

    def __init__(self, aggregate_id: uuid.UUID, version: int = 0) -> None:
        self.id = aggregate_id
        self.version = version
        self._pending: list[NewEvent] = []
        # Число применённых событий, включая ещё не записанные. Именно по нему
        # определяется существование агрегата: номер версии растёт только после
        # записи, и до неё команда, отданная сразу после создающей, видела бы
        # агрегат несуществующим.
        self._applied = 0
        self._init_state()

    # — восстановление —

    def _init_state(self) -> None:
        """Начальное состояние до применения событий."""

    @classmethod
    def load_with_events(cls, aggregate_id: uuid.UUID) -> tuple[Self, list[EventLog]]:
        """Агрегат и события, из которых он свёрнут, — одной выборкой.

        Нужно карточке: состояние и история приходят из одного источника, поэтому
        разойтись не могут. Отдельная выборка истории дала бы второй источник и
        возможность показать статус из одного момента, а историю из другого.
        """
        records = load(cls.aggregate_type, aggregate_id, limit=10_000)
        instance = cls(aggregate_id)
        for record in records:
            instance._dispatch(record.event_type, record.payload)
            instance.version = record.version
        return instance, records

    @classmethod
    def load(cls, aggregate_id: uuid.UUID) -> Self:
        instance, _ = cls.load_with_events(aggregate_id)
        return instance

    @classmethod
    def new(cls, aggregate_id: uuid.UUID | None = None) -> Self:
        """Создать пустой агрегат. Назван `new`, а не `create`, чтобы не
        сталкиваться с командами предметной области: у заявки `create` — это
        создание заявки, а не получение объекта."""
        return cls(aggregate_id or uuid.uuid4(), version=0)

    @property
    def exists(self) -> bool:
        return self._applied > 0

    def _dispatch(self, event_type: str, payload: dict[str, Any]) -> None:
        handler = getattr(self, f"_apply_{event_type.replace('.', '_')}", None)
        if handler is None:
            raise UnknownEvent(
                f"{type(self).__name__} не умеет применять событие {event_type!r}. "
                f"Журнал новее кода: добавьте обработчик _apply_"
                f"{event_type.replace('.', '_')}."
            )
        handler(payload)
        self._applied += 1

    # — порождение —

    def _emit(
        self,
        event_type: str,
        payload: dict[str, Any] | None = None,
        *,
        actor: dict[str, Any] | None = None,
        causation_id: uuid.UUID | None = None,
    ) -> None:
        """Накопить событие и сразу применить его к состоянию.

        Применение до записи нужно, чтобы несколько команд подряд видели результат
        предыдущих: иначе вторая команда приняла бы решение по устаревшему состоянию.
        """
        payload = payload or {}
        event = NewEvent(
            event_type=event_type,
            payload=payload,
            actor=actor or {},
            causation_id=causation_id,
        )
        self._dispatch(event_type, payload)
        self._pending.append(event)

    @property
    def pending(self) -> list[NewEvent]:
        return list(self._pending)

    def commit(self) -> list[EventLog]:
        """Записать накопленные события одной пачкой.

        Ожидаемая версия — та, на которой агрегат был восстановлен. Если за это
        время кто-то записал в агрегат, запись отвергается базой, и вызывающий
        получает `ConcurrencyError` (К-8).
        """
        if not self._pending:
            return []
        records = append(
            aggregate_type=self.aggregate_type,
            aggregate_id=self.id,
            expected_version=self.version,
            events=self._pending,
        )
        self.version += len(self._pending)
        self._pending.clear()
        return records

    def __repr__(self) -> str:
        return f"<{type(self).__name__} {self.id} v{self.version}>"
