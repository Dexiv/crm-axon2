"""Расчёт и расписание адаптера занятий (задача R3-60-12).

Предметная арифметика второй реализации: разовое занятие, абонемент со скидкой
отдельной строкой, отказ вместо выдуманной цены и выбор занятий по части суток.

Почему скидка отдельной строкой, а не вычетом из цены. Вычтенная скидка
исчезает: клиент видит сумму, которую не может сверить ни с прейскурантом, ни с
обещанной скидкой, а правило G1 — сумму, которой нет ни в одной строке. Строкой
же она проверяема обоими.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import pytest

from axon.adapters.common import errors
from axon.adapters.registry import registry
from axon.adapters.sport import testkit
from axon.adapters.sport.adapter import SportAdapter
from axon.adapters.sport.models import Booking, Price, Slot
from axon.core.ports.domain_adapter import (
    AdapterContext,
    AdapterError,
    OperationStatusCode,
)
from axon.core.tenancy import organization_scope
from axon.profiles.services import publish

pytestmark = pytest.mark.django_db

ЗАНЯТИЕ = testkit.С_МЕСТАМИ
АБОНЕМЕНТ = testkit.АБОНЕМЕНТ
ЦЕНА = testkit.ЦЕНА_ЗАНЯТИЯ


class Стенд:
    def __init__(self, организация: str, версия: str, день: date) -> None:
        self.организация = организация
        self.версия = версия
        self.день = день
        self.адаптер = SportAdapter()

    def контекст(self, *, key: str | None = None) -> AdapterContext:
        return AdapterContext(
            organization_id=self.организация,
            profile_version_id=self.версия,
            locale="ru-RU",
            timezone=testkit.ПОЯС,
            currency="KGS",
            request_id="тест",
            idempotency_key=key,
        )

    def занятие(self, час: int, вместимость: int | None = 10, услуга: str = ЗАНЯТИЕ):
        return Slot.objects.create(
            service_code=услуга,
            starts_at=datetime.combine(
                self.день, time(hour=час), tzinfo=ZoneInfo(testkit.ПОЯС)
            ),
            duration_min=60,
            capacity=вместимость,
            booked=0,
        )

    def поиск(self, **запрос):
        основа = {
            "service_code": ЗАНЯТИЕ,
            "date_from": self.день.isoformat(),
            "date_to": self.день.isoformat(),
        }
        return self.адаптер.search_offers({**основа, **запрос}, self.контекст())


@pytest.fixture
def стенд(world):
    """Организация с опубликованным профилем клуба и пустым расписанием."""
    with organization_scope(str(world.a.org.id)):
        версия = publish(testkit.profile(), catalog=registry)
        yield Стенд(
            организация=str(world.a.org.id),
            версия=str(версия.id),
            день=datetime.now(ZoneInfo(testkit.ПОЯС)).date() + timedelta(days=3),
        )


def test_разовое_занятие_одно_посещение(стенд):
    Price.objects.create(service_code=ЗАНЯТИЕ, amount_minor=ЦЕНА, currency="KGS")
    слот = стенд.занятие(9)

    расчёт = стенд.адаптер.quote(f"{ЗАНЯТИЕ}|{слот.id}", {}, стенд.контекст())

    assert len(расчёт.lines) == 1
    assert расчёт.lines[0].qty == 1
    assert расчёт.total.amount_minor == ЦЕНА
    assert расчёт.source_ref == "sport:prices@r1"


def test_разовое_занятие_несколько_посещений(стенд):
    Price.objects.create(service_code=ЗАНЯТИЕ, amount_minor=ЦЕНА, currency="KGS")
    слот = стенд.занятие(9)

    расчёт = стенд.адаптер.quote(
        f"{ЗАНЯТИЕ}|{слот.id}", {"visits": 5}, стенд.контекст()
    )

    assert расчёт.lines[0].qty == 5
    assert расчёт.total.amount_minor == 5 * ЦЕНА


def test_абонемент_со_скидкой_отдельной_строкой(стенд):
    """Итог равен сумме строк, включая отрицательную: сверить можно и то и то."""
    расчёт = стенд.адаптер.quote(f"{АБОНЕМЕНТ}|membership", {}, стенд.контекст())

    assert [с.code for с in расчёт.lines] == [
        f"{АБОНЕМЕНТ}_membership",
        f"{АБОНЕМЕНТ}_discount",
    ]
    assert расчёт.lines[1].total.amount_minor == -testkit.СКИДКА_АБОНЕМЕНТА
    assert расчёт.total.amount_minor == (
        testkit.ЦЕНА_АБОНЕМЕНТА - testkit.СКИДКА_АБОНЕМЕНТА
    )
    assert расчёт.total.amount_minor == sum(с.total.amount_minor for с in расчёт.lines)
    # Цена абонемента задана прайс-листом профиля, а не прейскурантом адаптера.
    assert расчёт.source_ref.startswith("profile:fallback@v")


def test_скидка_больше_цены_отвергается(world):
    """Итог ушёл бы в минус — клуб оказался бы должен клиенту. Это ошибка данных."""
    документ = testkit.profile()
    for услуга in документ["services"]:
        if услуга["code"] == АБОНЕМЕНТ:
            услуга["attrs"]["discount_minor"] = testkit.ЦЕНА_АБОНЕМЕНТА + 1

    with organization_scope(str(world.a.org.id)):
        версия = publish(документ, catalog=registry)
        стенд = Стенд(
            организация=str(world.a.org.id),
            версия=str(версия.id),
            день=date.today(),
        )
        with pytest.raises(AdapterError) as отказ:
            стенд.адаптер.quote(f"{АБОНЕМЕНТ}|membership", {}, стенд.контекст())
    assert отказ.value.code == errors.INVALID_PARAMS


def test_нет_цены_отказ_а_не_ноль(стенд):
    """У занятия нет ни прейскуранта, ни запасной цены — считать нечем."""
    слот = стенд.занятие(9)
    with pytest.raises(AdapterError) as отказ:
        стенд.адаптер.quote(f"{ЗАНЯТИЕ}|{слот.id}", {}, стенд.контекст())
    assert отказ.value.code == errors.RATE_NOT_FOUND


def test_занятие_без_цены_не_попадает_в_подбор(стенд):
    """Предложить то, чего нельзя посчитать, нельзя: цену потом назвать нечем."""
    стенд.занятие(9)
    assert стенд.поиск() == []


def test_выбор_по_части_суток(стенд):
    """Граница частей суток считается в поясе профиля, а не сервера (АИ-9)."""
    Price.objects.create(service_code=ЗАНЯТИЕ, amount_minor=ЦЕНА, currency="KGS")
    утреннее = стенд.занятие(9)
    стенд.занятие(19)

    варианты = стенд.поиск(part_of_day="morning")

    assert [в.offer_id for в in варианты] == [f"{ЗАНЯТИЕ}|{утреннее.id}"]
    assert варианты[0].attrs["start"].endswith("+06:00")


def test_неизвестная_часть_суток_отвергается(стенд):
    with pytest.raises(AdapterError) as отказ:
        стенд.поиск(part_of_day="ночь")
    assert отказ.value.code == errors.INVALID_PARAMS


def test_расписание_не_включает_абонементы(стенд):
    """Возможность SCHEDULE — упорядоченный список занятий, а не весь ассортимент."""
    Price.objects.create(service_code=ЗАНЯТИЕ, amount_minor=ЦЕНА, currency="KGS")
    стенд.занятие(19)
    стенд.занятие(9)

    расписание = стенд.адаптер.search_offers(
        {
            "kind": "schedule",
            "date_from": стенд.день.isoformat(),
            "date_to": стенд.день.isoformat(),
        },
        стенд.контекст(),
    )
    обычный_поиск = стенд.адаптер.search_offers(
        {
            "date_from": стенд.день.isoformat(),
            "date_to": стенд.день.isoformat(),
        },
        стенд.контекст(),
    )

    виды = {в.attrs.get("kind") for в in расписание}
    assert виды == {"session"}
    assert [в.attrs["start"] for в in расписание] == sorted(
        в.attrs["start"] for в in расписание
    )
    # Обычный поиск абонемент показывает: он тоже часть ассортимента.
    assert "membership" in {в.attrs.get("kind") for в in обычный_поиск}


def test_запись_на_занятие_без_учёта_мест_ждёт_сотрудника(стенд):
    """Зал не ведёт учёт мест: записать можно, подтвердить — нет (АИ-13)."""
    Price.objects.create(service_code=ЗАНЯТИЕ, amount_minor=ЦЕНА, currency="KGS")
    слот = стенд.занятие(9, вместимость=None)

    исход = стенд.адаптер.create_booking(
        {"kind": "session", "service_code": ЗАНЯТИЕ, "slot_id": str(слот.id)},
        стенд.контекст(key="ключ-без-учёта"),
    )

    assert исход.payload["booking_state"] == errors.STATE_PENDING_STAFF


def test_заполненное_занятие_отказывает(стенд):
    """«Мест нет» — это ответ источника, и он отличается от «не знаю»."""
    Price.objects.create(service_code=ЗАНЯТИЕ, amount_minor=ЦЕНА, currency="KGS")
    слот = стенд.занятие(9, вместимость=1)
    слот.booked = 1
    слот.save(update_fields=["booked"])

    исход = стенд.адаптер.create_booking(
        {"kind": "session", "service_code": ЗАНЯТИЕ, "slot_id": str(слот.id)},
        стенд.контекст(key="ключ-заполнено"),
    )

    assert исход.error_code == errors.NO_AVAILABILITY


def test_вид_записи_обязан_совпадать_с_единицей_услуги(стенд):
    """Абонемент нельзя записать как занятие: у него нет времени вовсе."""
    исход = стенд.адаптер.create_booking(
        {"kind": "session", "service_code": АБОНЕМЕНТ, "slot_id": "неважно"},
        стенд.контекст(key="ключ-вид"),
    )
    assert исход.error_code == errors.INVALID_PARAMS


# ─────────────────── места, повтор и вид варианта ───────────────────


def test_подтверждённая_запись_занимает_место(стенд):
    Price.objects.create(service_code=ЗАНЯТИЕ, amount_minor=ЦЕНА, currency="KGS")
    слот = стенд.занятие(9, вместимость=5)

    исход = стенд.адаптер.create_booking(
        {"kind": "session", "service_code": ЗАНЯТИЕ, "slot_id": str(слот.id)},
        стенд.контекст(key="ключ-место"),
    )

    assert исход.status is OperationStatusCode.OK
    assert исход.payload["booking_state"] == errors.STATE_CONFIRMED
    слот.refresh_from_db()
    assert слот.booked == 1


def test_повтор_не_занимает_место_второй_раз(стенд):
    """Повтор события в очереди — норма, а не исключение (ТЗ 3.2.3)."""
    Price.objects.create(service_code=ЗАНЯТИЕ, amount_minor=ЦЕНА, currency="KGS")
    слот = стенд.занятие(9, вместимость=5)
    параметры = {"kind": "session", "service_code": ЗАНЯТИЕ, "slot_id": str(слот.id)}

    первый = стенд.адаптер.create_booking(параметры, стенд.контекст(key="ключ-повтор"))
    второй = стенд.адаптер.create_booking(параметры, стенд.контекст(key="ключ-повтор"))

    assert первый.operation_ref == второй.operation_ref
    слот.refresh_from_db()
    assert слот.booked == 1
    assert Booking.objects.count() == 1


def test_посещений_больше_чем_свободных_мест(стенд):
    """Проверяется разница, а не только «заполнено»: двое на одно место — отказ."""
    Price.objects.create(service_code=ЗАНЯТИЕ, amount_minor=ЦЕНА, currency="KGS")
    слот = стенд.занятие(9, вместимость=3)
    слот.booked = 2
    слот.save(update_fields=["booked"])

    исход = стенд.адаптер.create_booking(
        {
            "kind": "session",
            "service_code": ЗАНЯТИЕ,
            "slot_id": str(слот.id),
            "visits": 2,
        },
        стенд.контекст(key="ключ-двое"),
    )

    assert исход.error_code == errors.NO_AVAILABILITY
    слот.refresh_from_db()
    assert слот.booked == 2
    assert Booking.objects.count() == 0


def test_расчёт_абонемента_по_ссылке_на_занятие_отвергается(стенд):
    """Расчёт, расходящийся с тем, что примет запись, — худший вид расхождения:
    клиенту названа одна цена, а оформлено другое."""
    слот = стенд.занятие(9)
    with pytest.raises(AdapterError) as отказ:
        стенд.адаптер.quote(f"{АБОНЕМЕНТ}|{слот.id}", {}, стенд.контекст())
    assert отказ.value.code == errors.OFFER_NOT_FOUND


def test_расчёт_занятия_как_абонемента_отвергается(стенд):
    Price.objects.create(service_code=ЗАНЯТИЕ, amount_minor=ЦЕНА, currency="KGS")
    with pytest.raises(AdapterError) as отказ:
        стенд.адаптер.quote(f"{ЗАНЯТИЕ}|membership", {}, стенд.контекст())
    assert отказ.value.code == errors.OFFER_NOT_FOUND


def test_негодная_ссылка_на_занятие_отвергается_до_обращения_к_базе(стенд):
    Price.objects.create(service_code=ЗАНЯТИЕ, amount_minor=ЦЕНА, currency="KGS")
    with pytest.raises(AdapterError) as отказ:
        стенд.адаптер.quote(f"{ЗАНЯТИЕ}|не-идентификатор", {}, стенд.контекст())
    assert отказ.value.code == errors.OFFER_NOT_FOUND


def test_прошедшее_занятие_не_предлагается(стенд):
    """Промежуток поиска начинается с полуночи, и в него попадает уже прошедшее."""
    Price.objects.create(service_code=ЗАНЯТИЕ, amount_minor=ЦЕНА, currency="KGS")
    сегодня = datetime.now(ZoneInfo(testkit.ПОЯС))
    прошедшее = Slot.objects.create(
        service_code=ЗАНЯТИЕ,
        starts_at=сегодня - timedelta(hours=2),
        duration_min=60,
        capacity=10,
    )
    будущее = Slot.objects.create(
        service_code=ЗАНЯТИЕ,
        starts_at=сегодня + timedelta(hours=2),
        duration_min=60,
        capacity=10,
    )

    # Окно захватывает и завтрашний день: прогон в 23 часа по поясу профиля
    # иначе выкинул бы «через два часа» за границу суток, и тест упал бы по
    # причине, к проверяемому правилу отношения не имеющей.
    варианты = стенд.адаптер.search_offers(
        {
            "service_code": ЗАНЯТИЕ,
            "date_from": (сегодня - timedelta(days=1)).date().isoformat(),
            "date_to": (сегодня + timedelta(days=1)).date().isoformat(),
        },
        стенд.контекст(),
    )

    ссылки = {в.offer_id for в in варианты}
    assert f"{ЗАНЯТИЕ}|{будущее.id}" in ссылки
    assert f"{ЗАНЯТИЕ}|{прошедшее.id}" not in ссылки


def test_расписание_показывает_занятие_без_цены(стенд):
    """Вопрос «когда занятия» к цене отношения не имеет (К-3, SCHEDULE)."""
    слот = стенд.занятие(9)  # цены у услуги нет вовсе

    расписание = стенд.адаптер.search_offers(
        {
            "kind": "schedule",
            "service_code": ЗАНЯТИЕ,
            "date_from": стенд.день.isoformat(),
            "date_to": стенд.день.isoformat(),
        },
        стенд.контекст(),
    )

    assert [в.offer_id for в in расписание] == [f"{ЗАНЯТИЕ}|{слот.id}"]
    # А в обычном подборе его нет: предложить то, чего нельзя посчитать, нельзя.
    assert стенд.поиск() == []
