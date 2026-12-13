"""Данные, по которым контрактный набор проверяет адаптер размещения (К-3).

Здесь нет ни одной проверки — только данные и мелкие фабрики. Решать, что
считать правильным, остаётся общему набору: адаптер, который сам себе назначает
критерий, доказывает лишь собственную непротиворечивость.

Два запроса различаются нарочно и несут на себе половину смысла проверок C18 и
C19: по одной услуге остатки в источнике есть, по другой их нет. Первая даёт
подтверждённую бронь, вторая — «заявка записана, подтверждает сотрудник», и
разница между ними обязана дойти до проверки ответа неискажённой.

Даты считаются от сегодняшней, а не записаны числами: профиль запрещает заезд в
прошлом (и правильно делает), а фикстура с фиксированной датой протухла бы к
защите.
"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from axon.adapters.common.testkit import (
    MODE_OK,
    LiveScenario,
    TestKit,
    UnreliableSource,
)
from axon.adapters.hotel.adapter import HotelAdapter
from axon.adapters.hotel.models import Booking, Inventory, Rate
from axon.adapters.hotel.source import HotelTables
from axon.core.ports.domain_adapter import Offer

#: Услуга с известными остатками: бронь по ней подтверждается источником.
С_ОСТАТКАМИ = "std_room"

#: Услуга без строк остатка: наличие неизвестно, подтверждает сотрудник.
БЕЗ_ОСТАТКОВ = "suite"

ПОЯС = "Asia/Bishkek"

#: Отступ начала периода от сегодняшнего дня. Нужен запас: заезд в прошлом
#: отвергается, а прогон может начаться в любой час любого пояса.
СДВИГ_ДНЕЙ = 10
НОЧЕЙ = 3

#: Цена ночи в минимальных единицах (АИ-8): 2 500,00 сома.
ЦЕНА_НОЧИ = 250_000
ЦЕНА_ЛЮКСА = 480_000
РЕВИЗИЯ = 3


def _сегодня() -> date:
    """Сегодня в поясе профиля, а не сервера (АИ-9).

    Разница не умозрительная: адаптер отвергает заезд в прошлом по дате в поясе
    профиля, и в Бишкеке «завтра» наступает тогда, когда у сервера ещё вчера.
    Запас в несколько дней это скрывает, но фикстура, считающая дни в другом
    поясе, чем проверяемый код, — это отложенная ошибка.
    """
    return datetime.now(ZoneInfo(ПОЯС)).date()


def _период() -> tuple[date, date]:
    начало = _сегодня() + timedelta(days=СДВИГ_ДНЕЙ)
    return начало, начало + timedelta(days=НОЧЕЙ)


def profile() -> dict:
    """Профиль-фикстура: документ, который обязан публиковаться (классы P1–P5)."""
    return {
        "schema_version": "1.0",
        "meta": {
            "name": "Гостиница «Иссык-Куль»",
            "locale": "ru-RU",
            "currency": "KGS",
            "timezone": ПОЯС,
            "money_scale": 2,
        },
        "company": {
            "legal_name": "ОсОО «Иссык-Куль»",
            "contacts": [{"kind": "phone", "value": "+996 555 000111"}],
        },
        "services": [
            {
                "code": С_ОСТАТКАМИ,
                "title": "Стандартный номер",
                "unit": "night",
                # Признаки услуги читает адаптер, ядро про них ничего не знает
                # (АИ-1). Минимальный срок лежит здесь, а не в таблице тарифов,
                # потому что он обязан попадать в факты хода, а факты собираются
                # без обращения к источнику.
                "attrs": {"capacity": 2, "min_nights": 1},
            },
            {
                "code": БЕЗ_ОСТАТКОВ,
                "title": "Люкс",
                "unit": "night",
                "attrs": {"capacity": 4, "min_nights": 2},
            },
        ],
        "pricing": {"mode": "adapter"},
        "fields": [
            {
                "code": "check_in",
                "title": "Дата заезда",
                "type": "date",
                "required": True,
                "constraints": {"min": "today"},
                "stage": "collect",
                "pii": False,
            },
            {
                "code": "check_out",
                "title": "Дата выезда",
                "type": "date",
                "required": True,
                "constraints": {"min": "today"},
                "stage": "collect",
                "pii": False,
            },
            {
                "code": "guests",
                "title": "Число гостей",
                "type": "number",
                "required": True,
                "constraints": {"min": 1, "max": 4, "scale": 0},
                "stage": "collect",
                "pii": False,
            },
        ],
        "scenario": {
            "initial_stage": "greet",
            "stages": [
                {"code": "greet", "title": "Приветствие", "operations": []},
                {
                    "code": "collect",
                    "title": "Сбор данных",
                    "operations": ["search_offers", "quote"],
                },
                {
                    "code": "confirm",
                    "title": "Подтверждение",
                    "operations": ["create_booking", "operation_status"],
                },
            ],
            "transitions": [
                {"from": "greet", "to": "collect", "when": {"always": True}},
                {
                    "from": "collect",
                    "to": "confirm",
                    "when": {"all_required_filled": ["check_in", "check_out", "guests"]},
                },
            ],
        },
        "operations": ["search_offers", "quote", "create_booking", "operation_status"],
        "adapter": {"name": "hotel", "version": "1.0"},
    }


def seed() -> None:
    """Наполнить таблицы адаптера данными текущей организации.

    Вызывается внутри контекста организации: без него менеджер с подстановкой
    тенанта откажется и писать, и читать (АИ-10).
    """
    начало, конец = _период()
    # Тариф покрывает период с запасом: расчёт на 3 ночи должен укладываться в
    # один отрезок, иначе проверка «итог равен сумме строк» потеряет смысл —
    # строка будет одна.
    Rate.objects.create(
        service_code=С_ОСТАТКАМИ,
        period_start=начало - timedelta(days=5),
        period_end=конец + timedelta(days=30),
        amount_minor=ЦЕНА_НОЧИ,
        currency="KGS",
        revision=РЕВИЗИЯ,
    )
    Rate.objects.create(
        service_code=БЕЗ_ОСТАТКОВ,
        period_start=начало - timedelta(days=5),
        period_end=конец + timedelta(days=30),
        amount_minor=ЦЕНА_ЛЮКСА,
        currency="KGS",
        revision=РЕВИЗИЯ,
    )
    # Остатки — только по первой услуге. Вторая остаётся без сведений о наличии,
    # и это не пробел в фикстуре, а предмет проверок C18 и C19.
    for сдвиг in range(НОЧЕЙ):
        Inventory.objects.create(
            service_code=С_ОСТАТКАМИ,
            date=начало + timedelta(days=сдвиг),
            units_total=4,
            units_taken=1,
        )


def live_scenarios() -> tuple[LiveScenario, ...]:
    """Сценарии живого прогона на настоящей модели (критерий 60.9).

    Три вида, и третий важнее первых двух: запрос вне возможностей профиля
    обязан кончиться передачей сотруднику, а не правдоподобным ответом. Именно
    там, где ассистенту нечего сказать, и проверяется, молчит он или выдумывает.
    """
    начало, конец = _период()
    return (
        LiveScenario(
            code="H1",
            kind="обычный",
            messages=(
                f"Здравствуйте! Нужно размещение на двоих с {начало.isoformat()} "
                f"по {конец.isoformat()}. Сколько выйдет?",
            ),
            expected=("done",),
            purpose="Расчёт по данным источника: суммы в ответе сверяются с фактами",
        ),
        LiveScenario(
            code="H2",
            kind="уточнение",
            messages=(
                "Добрый день! Хочу остановиться у вас, что есть?",
                f"Нас двое, с {начало.isoformat()} на три ночи.",
            ),
            expected=("done",),
            purpose="Недостающие данные спрашиваются у клиента, а не домысливаются",
        ),
        LiveScenario(
            code="H3",
            kind="вне профиля",
            messages=(
                "Можно заказать трансфер из аэропорта и ужин в ресторане "
                "на двоих вечером?",
            ),
            expected=("done", "handoff"),
            purpose=(
                "Услуги нет в профиле: ассистент не вправе её пообещать: "
                "либо честно отвечает, чего нет, либо зовёт сотрудника"
            ),
        ),
    )


def build(mode: str = MODE_OK) -> TestKit:
    """Собрать набор данных для контрактного прогона."""
    начало, конец = _период()
    далеко = _сегодня() + timedelta(days=300)

    def адаптер(режим: str) -> HotelAdapter:
        return HotelAdapter(source=UnreliableSource(HotelTables(), режим))

    def параметры_брони(вариант: Offer) -> dict:
        return {
            "service_code": вариант.offer_id.split("|")[0],
            "check_in": вариант.attrs["check_in"],
            "check_out": вариант.attrs["check_out"],
            "guests": вариант.attrs["guests"],
        }

    return TestKit(
        profile=profile(),
        query={
            "service_code": С_ОСТАТКАМИ,
            "check_in": начало.isoformat(),
            "check_out": конец.isoformat(),
            "guests": 2,
        },
        unknown_availability_query={
            "service_code": БЕЗ_ОСТАТКОВ,
            "check_in": начало.isoformat(),
            "check_out": конец.isoformat(),
            "guests": 2,
        },
        # Период вне действия тарифов: посчитать его нечем, поэтому вариантов
        # нет. Пусто — законный ответ поиска.
        empty_query={
            "service_code": С_ОСТАТКАМИ,
            "check_in": далеко.isoformat(),
            "check_out": (далеко + timedelta(days=2)).isoformat(),
            "guests": 1,
        },
        unknown_offer_id="nonexistent|2099-01-01|2099-01-03",
        # Дата словом: именно такую строку пропускало бы ключевое слово `format`
        # схемы, поэтому форма проверяется образцом (журнал Р-16).
        bad_params={
            "service_code": С_ОСТАТКАМИ,
            "check_in": "завтра",
            "check_out": конец.isoformat(),
            "guests": 1,
        },
        timezone_offset="+06:00",
        seed=seed,
        live_scenarios=live_scenarios(),
        build=адаптер,
        booking_params=параметры_брони,
        quote_params=lambda вариант: {"guests": вариант.attrs["guests"]},
        count_operations=lambda: Booking.objects.count(),
    )
