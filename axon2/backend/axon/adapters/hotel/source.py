"""Источник адаптера размещения: собственные таблицы (ТЗ роли R3, раздел 6.5).

Источник отделён от адаптера ради одной способности контрактного набора —
проверять поведение при недоступном источнике и при потерянном ответе (C13,
C14). Подменять ради этого внутренности адаптера значило бы написать тест,
знающий устройство реализации, то есть перестать проверять контракт.

Здесь только работа с данными. Никаких правил предметной области: что считать
корректной датой заезда и как разложить цену по строкам — дело адаптера.

Две вещи сделаны строго и объясняются ниже по месту: блокировка строк остатка
перед проверкой свободных единиц и поиск по ключу идемпотентности **до** любой
записи.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date

from django.db import transaction

from axon.adapters.common.errors import STATE_CONFIRMED, STATE_PENDING_STAFF
from axon.adapters.common.source import (
    AdapterSource,
    NoAvailability,
    scope_of,
    сохранить_однажды,
)
from axon.adapters.hotel.models import Booking, Inventory, Rate
from axon.core.ports.domain_adapter import AdapterContext


@dataclass(frozen=True)
class RateRow:
    """Строка прейскуранта в том виде, в каком её читает адаптер."""

    service_code: str
    period_start: date
    period_end: date
    amount_minor: int
    currency: str
    revision: int


@dataclass(frozen=True)
class BookingRequest:
    """Заявка на бронь: всё, что источнику нужно для записи."""

    service_code: str
    check_in: date
    check_out: date
    guests: int
    operation_ref: str
    idempotency_key: str
    amount_minor: int
    currency: str
    nights: tuple[date, ...]


class HotelTables(AdapterSource):
    """Данные размещения в собственных таблицах адаптера."""

    READS = frozenset({"rates", "inventory", "operation", "operation_by_key"})
    WRITES = frozenset({"reserve"})

    # ─────────────────────────── чтения ───────────────────────────

    def rates(
        self, service_code: str, начало: date, конец: date, ctx: AdapterContext
    ) -> list[RateRow]:
        """Тарифы, пересекающиеся с периодом `[начало, конец]` включительно."""
        with scope_of(ctx):
            строки = Rate.objects.filter(
                service_code=service_code,
                period_start__lte=конец,
                period_end__gte=начало,
            ).order_by("period_start")
            return [
                RateRow(
                    service_code=с.service_code,
                    period_start=с.period_start,
                    period_end=с.period_end,
                    amount_minor=с.amount_minor,
                    currency=с.currency,
                    revision=с.revision,
                )
                for с in строки
            ]

    def inventory(
        self, service_code: str, ночи: tuple[date, ...], ctx: AdapterContext
    ) -> dict[date, int]:
        """Свободные единицы по датам. Даты без строки в ответ НЕ попадают.

        Отсутствие ключа — это «источник не знает», и подставлять вместо него
        ноль нельзя: ноль означал бы «мест нет», то есть ответ, которого источник
        не давал (АИ-7).
        """
        if not ночи:
            return {}
        with scope_of(ctx):
            строки = Inventory.objects.filter(service_code=service_code, date__in=ночи)
            return {с.date: с.free for с in строки}

    def operation(self, operation_ref: str, ctx: AdapterContext) -> dict | None:
        with scope_of(ctx):
            запись = Booking.objects.filter(operation_ref=operation_ref).first()
        return _как_словарь(запись) if запись is not None else None

    def operation_by_key(self, key: str, ctx: AdapterContext) -> dict | None:
        """Запись брони по ключу идемпотентности.

        Отдельно от чтения по ссылке: разбор повтора идёт до любой проверки
        параметров, и ссылки на этом шаге ещё может не быть — записи прежних
        версий адаптера могли получить её по другому правилу.
        """
        with scope_of(ctx):
            запись = Booking.objects.filter(idempotency_key=key).first()
        return _как_словарь(запись) if запись is not None else None

    # ─────────────────────────── изменение ───────────────────────────

    def reserve(self, заявка: BookingRequest, ctx: AdapterContext) -> dict:
        """Записать бронь. Повтор с тем же ключом возвращает прежнюю запись.

        Возвращает словарь записи. Поднимает `NoAvailability`, если источник
        знает, что мест нет; состояние `pending_staff` означает «заявка
        записана, наличие подтверждает сотрудник» и отказом не является.
        """
        with scope_of(ctx), transaction.atomic():
            # Поиск по ключу идёт первым и внутри транзакции: иначе два
            # одновременных повтора одного события прошли бы проверку оба и
            # создали две брони. Уникальный индекс по ключу — вторая линия.
            прежняя = (
                Booking.objects.select_for_update()
                .filter(idempotency_key=заявка.idempotency_key)
                .first()
            )
            if прежняя is not None:
                return _как_словарь(прежняя)

            # Блокировка строк остатка до проверки свободных единиц. Между
            # «посмотрел, что свободно» и «занял» всегда есть окно, и без
            # блокировки в него попадают две брони на последнее место.
            остатки = {
                с.date: с
                for с in Inventory.objects.select_for_update()
                .filter(service_code=заявка.service_code, date__in=заявка.nights)
                .order_by("date")
            }

            # «Мест нет» проверяется ПЕРВЫМ и по тем ночам, про которые источник
            # знает. Порядок существен: если одна ночь заполнена, а про другую
            # сведений нет, это всё равно отказ, а не «подтвердит сотрудник».
            # Обратный порядок записывал бы заявку на период, в котором источник
            # уже сказал «нет», и сотрудник получал бы её на разбор зря.
            занятые = [д for д, с in остатки.items() if с.free <= 0]
            if занятые:
                raise NoAvailability(f"Нет свободных единиц на даты: {sorted(занятые)}")

            if len(остатки) == len(заявка.nights):
                состояние = STATE_CONFIRMED
            else:
                # Часть ночей без сведений об остатке. Занимать то, о чём
                # неизвестно, нельзя: подтверждением это не станет, а остаток по
                # известным ночам испортит. Заявка записывается целиком, наличие
                # подтверждает сотрудник.
                состояние = STATE_PENDING_STAFF

            def создать() -> Booking:
                return Booking.objects.create(
                    operation_ref=заявка.operation_ref,
                    idempotency_key=заявка.idempotency_key,
                    service_code=заявка.service_code,
                    check_in=заявка.check_in,
                    check_out=заявка.check_out,
                    guests=заявка.guests,
                    booking_state=состояние,
                    amount_minor=заявка.amount_minor,
                    currency=заявка.currency,
                )

            def найти() -> Booking | None:
                return Booking.objects.filter(
                    idempotency_key=заявка.idempotency_key
                ).first()

            запись, создана = сохранить_однажды(создать, найти)
            # Остаток уменьшается ТОЛЬКО если запись действительно создана этим
            # вызовом. Порядок «сначала запись, потом остаток» выбран ради этого:
            # два одновременных повтора одного события проходят поиск по ключу
            # оба (на несуществующей строке блокировать нечего), и второй
            # упирается в уникальный индекс. Уменьши остаток до записи — и он
            # уменьшился бы дважды на одну бронь, а откат вложенной транзакции
            # вернул бы только саму запись.
            if создана and состояние == STATE_CONFIRMED:
                for строка in остатки.values():
                    строка.units_taken += 1
                    строка.save(update_fields=["units_taken"])
            return _как_словарь(запись)



def _как_словарь(запись: Booking) -> dict:
    """Запись брони в виде, пригодном для `payload` результата операции.

    Моментов времени здесь нет нарочно: дата без времени смещения не несёт, а
    момент пришлось бы отдавать в поясе профиля, которого источник не знает
    (АИ-9). Пояс — дело адаптера, и преобразование живёт у него.
    """
    return {
        "operation_ref": запись.operation_ref,
        "idempotency_key": запись.idempotency_key,
        "booking_state": запись.booking_state,
        "service_code": запись.service_code,
        "check_in": запись.check_in.isoformat(),
        "check_out": запись.check_out.isoformat(),
        "guests": запись.guests,
        "amount_minor": запись.amount_minor,
        "currency": запись.currency,
    }
