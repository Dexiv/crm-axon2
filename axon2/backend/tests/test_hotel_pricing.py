"""Расчёт адаптера размещения: шесть случаев (задача R3-60-11).

Контрактный набор проверяет обещания контракта К-3 — одинаковые для любой
реализации. Здесь проверяется предметная арифметика, которая у этой реализации
своя: ночи, смена тарифа внутри срока и отказы вместо выдуманной цены.

Шесть случаев взяты из ТЗ роли R3 (раздел 8, таблица тестов): смена цены внутри
периода, одна ночь, тридцать ночей, нет тарифа, другая валюта, нулевой срок.
Седьмой добавлен сверх списка — запасная цена профиля: это второй источник цены,
и без него половина правила «нет тарифа — отказ, а не ноль» осталась бы
непроверенной.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from axon.adapters.common import errors
from axon.adapters.hotel import testkit
from axon.adapters.hotel.adapter import HotelAdapter
from axon.adapters.hotel.models import Booking, Inventory, Rate
from axon.adapters.registry import registry
from axon.core.ports.domain_adapter import (
    AdapterContext,
    AdapterError,
    OperationStatusCode,
)
from axon.core.tenancy import organization_scope
from axon.profiles.services import publish

pytestmark = pytest.mark.django_db

УСЛУГА = testkit.С_ОСТАТКАМИ
ЦЕНА = testkit.ЦЕНА_НОЧИ
ЦЕНА_В_СЕЗОН = 390_000


@pytest.fixture
def стенд(world):
    """Организация с опубликованным профилем гостиницы и пустыми таблицами."""
    with organization_scope(str(world.a.org.id)):
        версия = publish(testkit.profile(), catalog=registry)
        yield Стенд(
            организация=str(world.a.org.id),
            версия=str(версия.id),
            заезд=date.today() + timedelta(days=10),
        )


class Стенд:
    def __init__(self, организация: str, версия: str, заезд: date) -> None:
        self.организация = организация
        self.версия = версия
        self.заезд = заезд
        self.адаптер = HotelAdapter()

    def контекст(self, *, key: str | None = None) -> AdapterContext:
        return AdapterContext(
            organization_id=self.организация,
            profile_version_id=self.версия,
            locale="ru-RU",
            timezone="Asia/Bishkek",
            currency="KGS",
            request_id="тест",
            idempotency_key=key,
        )

    def тариф(
        self,
        сдвиг_начала: int,
        сдвиг_конца: int,
        сумма: int = ЦЕНА,
        валюта: str = "KGS",
        услуга: str = УСЛУГА,
    ) -> Rate:
        return Rate.objects.create(
            service_code=услуга,
            period_start=self.заезд + timedelta(days=сдвиг_начала),
            period_end=self.заезд + timedelta(days=сдвиг_конца),
            amount_minor=сумма,
            currency=валюта,
            revision=7,
        )

    def остаток(self, сдвиг: int, всего: int = 3, занято: int = 0) -> Inventory:
        return Inventory.objects.create(
            service_code=УСЛУГА,
            date=self.заезд + timedelta(days=сдвиг),
            units_total=всего,
            units_taken=занято,
        )

    def бронь(self, ночей: int, *, ключ: str, гостей: int = 1):
        return self.адаптер.create_booking(
            {
                "service_code": УСЛУГА,
                "check_in": self.заезд.isoformat(),
                "check_out": (self.заезд + timedelta(days=ночей)).isoformat(),
                "guests": гостей,
            },
            self.контекст(key=ключ),
        )

    def расчёт(self, ночей: int, услуга: str = УСЛУГА):
        ссылка = (
            f"{услуга}|{self.заезд.isoformat()}|"
            f"{(self.заезд + timedelta(days=ночей)).isoformat()}"
        )
        return self.адаптер.quote(ссылка, {}, self.контекст())


def test_смена_цены_внутри_периода_даёт_две_строки(стенд):
    """Тариф сменился посреди срока — в счёте это обязано быть видно.

    Одна усреднённая строка скрыла бы смену цены, и клиент не смог бы сверить
    счёт с прейскурантом, а правило G1 — с фактами хода.
    """
    стенд.тариф(0, 1, ЦЕНА)  # две ночи по обычной цене
    стенд.тариф(2, 10, ЦЕНА_В_СЕЗОН)  # дальше дороже

    расчёт = стенд.расчёт(4)

    assert [(с.qty, с.unit_price.amount_minor) for с in расчёт.lines] == [
        (2, ЦЕНА),
        (2, ЦЕНА_В_СЕЗОН),
    ]
    assert расчёт.total.amount_minor == 2 * ЦЕНА + 2 * ЦЕНА_В_СЕЗОН
    assert расчёт.source_ref == "hotel:rates@r7"


def test_одна_ночь(стенд):
    стенд.тариф(0, 10)
    расчёт = стенд.расчёт(1)
    assert len(расчёт.lines) == 1
    assert расчёт.lines[0].qty == 1
    assert расчёт.total.amount_minor == ЦЕНА


def test_тридцать_ночей_одной_строкой(стенд):
    """Длинный срок по одной цене — одна строка, а не тридцать: счёт читают люди."""
    стенд.тариф(0, 40)
    расчёт = стенд.расчёт(30)
    assert len(расчёт.lines) == 1
    assert расчёт.lines[0].qty == 30
    assert расчёт.total.amount_minor == 30 * ЦЕНА


def test_нет_тарифа_отказ_а_не_нулевая_цена(стенд):
    """Ноль вместо цены — это сумма, которой никто не назначал."""
    стенд.тариф(20, 30)  # период не покрывает запрошенные ночи
    with pytest.raises(AdapterError) as отказ:
        стенд.расчёт(3)
    assert отказ.value.code == errors.RATE_NOT_FOUND


def test_частичное_покрытие_тарифом_тоже_отказ(стенд):
    """Счёт, в котором половина ночей бесплатна, неверен так же, как пустой."""
    стенд.тариф(0, 1)
    with pytest.raises(AdapterError) as отказ:
        стенд.расчёт(4)
    assert отказ.value.code == errors.RATE_NOT_FOUND


def test_другая_валюта_отказ_без_конвертации(стенд):
    """Курс назначает организация, а не адаптер: пересчитать ему нечем."""
    стенд.тариф(0, 10, валюта="USD")
    with pytest.raises(AdapterError) as отказ:
        стенд.расчёт(2)
    assert отказ.value.code == errors.CURRENCY_MISMATCH


def test_нулевой_срок_отвергается(стенд):
    """Выезд в день заезда — ноль ночей: считать нечего, и это не цена 0."""
    стенд.тариф(0, 10)
    with pytest.raises(AdapterError) as отказ:
        стенд.расчёт(0)
    assert отказ.value.code == errors.INVALID_PARAMS


def test_запасная_цена_профиля_когда_тарифа_нет(world):
    """Второй источник цены: прайс-лист профиля, а не таблица адаптера.

    Ссылка на источник при этом обязана указывать на профиль с номером версии:
    иначе потом не восстановить, откуда взялась названная сумма (ТЗ 6.1).
    """
    документ = testkit.profile()
    документ["pricing"] = {
        "mode": "list",
        "fallback_price_list": [
            {"service_code": УСЛУГА, "amount_minor": 123_400, "currency": "KGS"}
        ],
    }
    with organization_scope(str(world.a.org.id)):
        версия = publish(документ, catalog=registry)
        стенд = Стенд(
            организация=str(world.a.org.id),
            версия=str(версия.id),
            заезд=date.today() + timedelta(days=10),
        )

        расчёт = стенд.расчёт(2)

        assert расчёт.total.amount_minor == 2 * 123_400
        assert расчёт.source_ref == f"profile:fallback@v{версия.number}"
        # Запасная цена назначена человеком в профиле и сама по себе не
        # истекает: срока у неё нет, и выдумывать его нельзя.
        assert расчёт.valid_until is None


def test_срок_действия_расчёта_до_конца_тарифа(стенд):
    """Расчёт действителен не «сутки», а до конца действующего тарифа."""
    конец = стенд.тариф(0, 10).period_end
    расчёт = стенд.расчёт(2)
    assert расчёт.valid_until == f"{конец.isoformat()}T23:59:59+06:00"


def test_наличие_известно_только_при_остатках_на_каждую_ночь(стенд):
    """Частичное знание о периоде наличия не подтверждает (АИ-7)."""
    стенд.тариф(0, 10)
    Inventory.objects.create(
        service_code=УСЛУГА, date=стенд.заезд, units_total=3, units_taken=1
    )

    варианты = стенд.адаптер.search_offers(
        {
            "service_code": УСЛУГА,
            "check_in": стенд.заезд.isoformat(),
            "check_out": (стенд.заезд + timedelta(days=2)).isoformat(),
        },
        стенд.контекст(),
    )

    assert [в.availability_known for в in варианты] == [False]
    assert варианты[0].attrs["free_units"] is None


# ─────────────────── наличие, остатки и повтор операции ───────────────────


def test_подтверждённая_бронь_уменьшает_остаток(стенд):
    стенд.тариф(0, 10)
    остаток = стенд.остаток(0, всего=3, занято=1)

    исход = стенд.бронь(1, ключ="ключ-уменьшение")

    assert исход.status is OperationStatusCode.OK
    assert исход.payload["booking_state"] == errors.STATE_CONFIRMED
    остаток.refresh_from_db()
    assert остаток.units_taken == 2, "остаток не уменьшился после подтверждённой брони"


def test_занятая_ночь_отказывает(стенд):
    """«Мест нет» — ответ источника, и он отличается от «не знаю»."""
    стенд.тариф(0, 10)
    стенд.остаток(0, всего=2, занято=2)

    исход = стенд.бронь(1, ключ="ключ-занято")

    assert исход.status is OperationStatusCode.FAILED
    assert исход.error_code == errors.NO_AVAILABILITY
    assert Booking.objects.count() == 0


def test_заполненная_ночь_сильнее_неизвестности(стенд):
    """Одна ночь занята, про другую сведений нет — это отказ, а не «подтвердит
    сотрудник». Иначе сотрудник получал бы на разбор заявку на период, в котором
    источник уже сказал «нет»."""
    стенд.тариф(0, 10)
    стенд.остаток(0, всего=1, занято=1)  # первая ночь занята
    # про вторую ночь строки остатка нет вовсе

    исход = стенд.бронь(2, ключ="ключ-смешанно")

    assert исход.error_code == errors.NO_AVAILABILITY
    assert Booking.objects.count() == 0


def test_повтор_после_исчезновения_тарифа_возвращает_прежнюю_запись(стенд):
    """Главное свойство идемпотентности: повтор отвечает о том, что уже сделано.

    К моменту повтора условия могли измениться — тариф сняли, дата наступила,
    услугу убрали из профиля. Перепроверять их бессмысленно: операция выполнена.
    Ответь отказом — и вызывающий решит, что операции нет, и создаст вторую.
    """
    тариф = стенд.тариф(0, 10)
    стенд.остаток(0, всего=3, занято=0)
    первый = стенд.бронь(1, ключ="ключ-повтора")
    assert первый.status is OperationStatusCode.OK

    тариф.delete()  # прейскурант переписали между двумя доставками события

    повтор = стенд.бронь(1, ключ="ключ-повтора")

    assert повтор.status is OperationStatusCode.OK
    assert повтор.operation_ref == первый.operation_ref
    assert повтор.payload["offer_id"] == первый.payload["offer_id"]
    assert Booking.objects.count() == 1


def test_повтор_не_уменьшает_остаток_второй_раз(стенд):
    стенд.тариф(0, 10)
    остаток = стенд.остаток(0, всего=3, занято=0)

    стенд.бронь(1, ключ="ключ-дважды")
    стенд.бронь(1, ключ="ключ-дважды")

    остаток.refresh_from_db()
    assert остаток.units_taken == 1, "повтор события занял место второй раз"


# ─────────────────── дефекты прейскуранта ───────────────────


def test_пересекающиеся_тарифы_отвергаются(стенд):
    """Два тарифа на одну дату: цена зависела бы от порядка строк в таблице."""
    стенд.тариф(0, 10, ЦЕНА)
    стенд.тариф(1, 5, ЦЕНА_В_СЕЗОН)

    with pytest.raises(AdapterError) as отказ:
        стенд.расчёт(3)
    assert отказ.value.code == errors.RATE_AMBIGUOUS


def test_запасная_цена_в_чужой_валюте_отвергается(world):
    """Строка прайс-листа несёт свою валюту, и она может не совпасть с профилем."""
    документ = testkit.profile()
    документ["pricing"] = {
        "mode": "list",
        "fallback_price_list": [
            {"service_code": УСЛУГА, "amount_minor": 1_000, "currency": "USD"}
        ],
    }
    with organization_scope(str(world.a.org.id)):
        версия = publish(документ, catalog=registry)
        стенд = Стенд(
            организация=str(world.a.org.id),
            версия=str(версия.id),
            заезд=date.today() + timedelta(days=10),
        )
        with pytest.raises(AdapterError) as отказ:
            стенд.расчёт(2)
    assert отказ.value.code == errors.CURRENCY_MISMATCH


def test_минимальный_срок_соблюдается_а_не_только_объявляется(стенд):
    """Условие, названное в ответе и тут же нарушенное, хуже его отсутствия."""
    услуга = testkit.БЕЗ_ОСТАТКОВ  # в профиле у неё min_nights = 2
    стенд.тариф(0, 10, услуга=услуга)

    with pytest.raises(AdapterError) as отказ:
        стенд.расчёт(1, услуга=услуга)
    assert отказ.value.code == errors.INVALID_PARAMS

    # Два дня — укладывается, и расчёт проходит.
    assert стенд.расчёт(2, услуга=услуга).total.amount_minor == 2 * ЦЕНА


def test_негодное_число_гостей_отвергается_а_не_заменяется(стенд):
    """Подставить единицу вместо непонятого числа — значит обойти и вместимость."""
    стенд.тариф(0, 10)
    with pytest.raises(AdapterError) as отказ:
        стенд.адаптер.search_offers(
            {
                "service_code": УСЛУГА,
                "check_in": стенд.заезд.isoformat(),
                "check_out": (стенд.заезд + timedelta(days=1)).isoformat(),
                "guests": "двое",
            },
            стенд.контекст(),
        )
    assert отказ.value.code == errors.INVALID_PARAMS


def test_огромный_период_в_ссылке_отвергается_до_разворота(стенд):
    """Иначе «услуга|2000-01-01|9999-12-31» развернулось бы в три миллиона дат."""
    with pytest.raises(AdapterError) as отказ:
        стенд.адаптер.quote(f"{УСЛУГА}|2000-01-01|9999-12-31", {}, стенд.контекст())
    assert отказ.value.code == errors.INVALID_PARAMS
