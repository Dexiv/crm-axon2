"""Источник адаптера занятий: собственные таблицы (ТЗ роли R3, раздел 6.6).

Устроен так же, как источник первого адаптера, и это единственное, что у них
общее: состав методов. Имена методов разные — у расписания и у остатков по дням
нет общего правильного имени, и придумывать его значило бы подгонять предметную
область под форму испытательной обёртки. Обёртка поэтому и работает по спискам
`READS`/`WRITES`, а не по именам.

Никаких правил предметной области здесь нет: что считать утренним занятием и как
считать абонемент — дело адаптера.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from django.db import transaction

from axon.adapters.common.errors import STATE_CONFIRMED, STATE_PENDING_STAFF
from axon.adapters.common.source import (
    AdapterSource,
    NoAvailability,
    scope_of,
    сохранить_однажды,
)
from axon.adapters.sport.models import Booking, Price, Slot
from axon.core.ports.domain_adapter import AdapterContext


@dataclass(frozen=True)
class SlotRow:
    """Занятие расписания в том виде, в каком его читает адаптер."""

    slot_id: str
    service_code: str
    starts_at: datetime
    duration_min: int
    #: `None` — учёт мест не ведётся. Это не ноль и не «свободно».
    free_places: int | None
    capacity_known: bool


@dataclass(frozen=True)
class PriceRow:
    service_code: str
    amount_minor: int
    currency: str
    revision: int


@dataclass(frozen=True)
class BookingRequest:
    """Заявка на запись: всё, что источнику нужно для строки."""

    kind: str
    service_code: str
    slot_id: str | None
    visits: int
    operation_ref: str
    idempotency_key: str
    amount_minor: int
    currency: str


class SportTables(AdapterSource):
    """Расписание, цены и записи в собственных таблицах адаптера."""

    READS = frozenset({"slots", "price", "operation", "operation_by_key"})
    WRITES = frozenset({"reserve"})

    # ─────────────────────────── чтения ───────────────────────────

    def slots(
        self,
        service_code: str | None,
        с: datetime,
        по: datetime,
        ctx: AdapterContext,
    ) -> list[SlotRow]:
        """Занятия в промежутке, по возрастанию времени начала."""
        with scope_of(ctx):
            выборка = Slot.objects.filter(starts_at__gte=с, starts_at__lte=по)
            if service_code:
                выборка = выборка.filter(service_code=service_code)
            return [
                SlotRow(
                    slot_id=str(слот.id),
                    service_code=слот.service_code,
                    starts_at=слот.starts_at,
                    duration_min=слот.duration_min,
                    free_places=слот.free,
                    capacity_known=слот.capacity is not None,
                )
                for слот in выборка.order_by("starts_at", "service_code")
            ]

    def price(self, service_code: str, ctx: AdapterContext) -> PriceRow | None:
        """Цена услуги у источника. `None` — цены нет, подставлять ноль нельзя."""
        with scope_of(ctx):
            строка = Price.objects.filter(service_code=service_code).first()
        if строка is None:
            return None
        return PriceRow(
            service_code=строка.service_code,
            amount_minor=строка.amount_minor,
            currency=строка.currency,
            revision=строка.revision,
        )

    def operation(self, operation_ref: str, ctx: AdapterContext) -> dict | None:
        with scope_of(ctx):
            запись = Booking.objects.filter(operation_ref=operation_ref).first()
        return _как_словарь(запись) if запись is not None else None

    def operation_by_key(self, key: str, ctx: AdapterContext) -> dict | None:
        """Запись по ключу идемпотентности: нужна разбору повтора."""
        with scope_of(ctx):
            запись = Booking.objects.filter(idempotency_key=key).first()
        return _как_словарь(запись) if запись is not None else None

    # ─────────────────────────── изменение ───────────────────────────

    def reserve(self, заявка: BookingRequest, ctx: AdapterContext) -> dict:
        """Записать на занятие либо принять заявку на абонемент.

        Поднимает `NoAvailability`, когда источник знает, что мест нет.
        Состояние `pending_staff` отказом не является: заявка принята, а
        подтверждает её сотрудник.
        """
        with scope_of(ctx), transaction.atomic():
            # Поиск по ключу — первым и в транзакции: два одновременных повтора
            # одного события иначе прошли бы проверку оба.
            прежняя = (
                Booking.objects.select_for_update()
                .filter(idempotency_key=заявка.idempotency_key)
                .first()
            )
            if прежняя is not None:
                return _как_словарь(прежняя)

            слот = None
            состояние = STATE_PENDING_STAFF
            if заявка.slot_id:
                # Блокировка строки занятия до проверки свободных мест: между
                # «посмотрел» и «занял» есть окно, и в него попадают две записи
                # на последнее место.
                слот = (
                    Slot.objects.select_for_update()
                    .filter(pk=заявка.slot_id, service_code=заявка.service_code)
                    .first()
                )
                if слот is None:
                    raise SlotNotFound(f"Занятия {заявка.slot_id} нет в расписании")
                if слот.capacity is None:
                    # Учёт мест не ведётся: записать можно, подтвердить — нет.
                    состояние = STATE_PENDING_STAFF
                elif слот.capacity - слот.booked < заявка.visits:
                    raise NoAvailability(
                        f"Свободных мест {слот.capacity - слот.booked}, "
                        f"а записывают {заявка.visits}"
                    )
                else:
                    состояние = STATE_CONFIRMED

            def создать() -> Booking:
                return Booking.objects.create(
                    operation_ref=заявка.operation_ref,
                    idempotency_key=заявка.idempotency_key,
                    kind=заявка.kind,
                    service_code=заявка.service_code,
                    slot=слот,
                    visits=заявка.visits,
                    booking_state=состояние,
                    amount_minor=заявка.amount_minor,
                    currency=заявка.currency,
                )

            def найти() -> Booking | None:
                return Booking.objects.filter(
                    idempotency_key=заявка.idempotency_key
                ).first()

            запись, создана = сохранить_однажды(создать, найти)
            # Место занимается ТОЛЬКО если запись создана этим вызовом, и уже
            # после неё: два одновременных повтора одного события проходят поиск
            # по ключу оба, и второй упирается в уникальный индекс. Займи место
            # раньше записи — и оно было бы занято дважды на одну запись.
            if создана and состояние == STATE_CONFIRMED and слот is not None:
                слот.booked += заявка.visits
                слот.save(update_fields=["booked"])
            return _как_словарь(запись)


class SlotNotFound(RuntimeError):
    """Занятия с такой ссылкой в расписании организации нет."""


def _как_словарь(запись: Booking) -> dict:
    """Запись в виде, пригодном для `payload` результата операции.

    Моментов времени здесь нет: их пришлось бы отдавать в поясе профиля, а пояс
    известен адаптеру, не источнику (АИ-9).
    """
    return {
        "operation_ref": запись.operation_ref,
        "idempotency_key": запись.idempotency_key,
        "booking_state": запись.booking_state,
        "kind": запись.kind,
        "service_code": запись.service_code,
        "slot_id": str(запись.slot_id) if запись.slot_id else None,
        "visits": запись.visits,
        "amount_minor": запись.amount_minor,
        "currency": запись.currency,
    }
