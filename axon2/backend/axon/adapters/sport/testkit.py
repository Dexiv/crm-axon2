"""Данные, по которым контрактный набор проверяет адаптер занятий (К-3).

Набор устроен так же, как у первого адаптера, и это единственное сходство:
данные внутри другие, потому что другая предметная область. Общий набор тестов
их не различает — он спрашивает одно и то же и у того, и у другого.

Три услуги не для полноты картины, а ради трёх разных ответов о наличии:

* занятие с известной вместимостью — бронь подтверждается источником;
* занятие в зале, где учёт мест не ведётся, — «записано, подтверждает
  сотрудник», наличие остаётся неизвестным;
* абонемент — цена берётся из запасного прайс-листа профиля, а не из
  прейскуранта адаптера. Так в прогоне оказываются оба источника цены.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from axon.adapters.common.testkit import (
    MODE_OK,
    LiveScenario,
    TestKit,
    UnreliableSource,
)
from axon.adapters.sport.adapter import SportAdapter
from axon.adapters.sport.models import Booking, Price, Slot
from axon.adapters.sport.source import SportTables
from axon.core.ports.domain_adapter import Offer

#: Занятие с известной вместимостью: запись подтверждается.
С_МЕСТАМИ = "yoga"

#: Занятие в зале без учёта мест: наличие неизвестно.
БЕЗ_УЧЁТА = "boxing"

#: Абонемент: цена только в запасном прайс-листе профиля.
АБОНЕМЕНТ = "monthly_pass"

ПОЯС = "Asia/Bishkek"
СДВИГ_ДНЕЙ = 3
ЗАНЯТИЙ = 3

#: Цены в минимальных единицах (АИ-8).
ЦЕНА_ЗАНЯТИЯ = 45_000
ЦЕНА_БОКСА = 60_000
ЦЕНА_АБОНЕМЕНТА = 300_000
СКИДКА_АБОНЕМЕНТА = 30_000
РЕВИЗИЯ = 2


def _первый_день() -> date:
    return datetime.now(ZoneInfo(ПОЯС)).date() + timedelta(days=СДВИГ_ДНЕЙ)


def _начало(день: date, час: int) -> datetime:
    """Момент начала занятия в поясе профиля; в базу он уйдёт в UTC."""
    return datetime.combine(день, time(hour=час), tzinfo=ZoneInfo(ПОЯС))


def profile() -> dict:
    """Профиль-фикстура: документ, который обязан публиковаться (классы P1–P5)."""
    return {
        "schema_version": "1.0",
        "meta": {
            "name": "Спортивный клуб «Ала-Тоо»",
            "locale": "ru-RU",
            "currency": "KGS",
            "timezone": ПОЯС,
            "money_scale": 2,
        },
        "company": {
            "legal_name": "ОсОО «Ала-Тоо Спорт»",
            "contacts": [{"kind": "phone", "value": "+996 555 112233"}],
        },
        "services": [
            {
                "code": С_МЕСТАМИ,
                "title": "Йога",
                "unit": "session",
                "attrs": {"duration_min": 60},
            },
            {
                "code": БЕЗ_УЧЁТА,
                "title": "Бокс",
                "unit": "session",
                "attrs": {"duration_min": 90},
            },
            {
                "code": АБОНЕМЕНТ,
                "title": "Абонемент на месяц",
                "unit": "membership",
                # Признаки абонемента читает адаптер: ядро про них не знает
                # (АИ-1). Скидка идёт отдельной строкой расчёта, а не вычетом
                # из цены, — иначе клиенту нечего проверить, а правилу G1 нечего
                # сверить со строками.
                "attrs": {
                    "visits": 8,
                    "valid_days": 30,
                    "discount_minor": СКИДКА_АБОНЕМЕНТА,
                },
            },
        ],
        # Запасной прайс-лист: по нему считается абонемент. Прейскурант адаптера
        # его не знает, и это нарочно — в прогоне участвуют оба источника цены.
        "pricing": {
            "mode": "list",
            "fallback_price_list": [
                {
                    "service_code": АБОНЕМЕНТ,
                    "amount_minor": ЦЕНА_АБОНЕМЕНТА,
                    "currency": "KGS",
                }
            ],
        },
        "fields": [
            {
                "code": "visit_date",
                "title": "Дата занятия",
                "type": "date",
                "required": True,
                "constraints": {"min": "today"},
                "stage": "collect",
                "pii": False,
            },
            {
                "code": "visits",
                "title": "Число посещений",
                "type": "number",
                "required": False,
                "constraints": {"min": 1, "max": 20, "scale": 0},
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
                    "title": "Подбор занятия",
                    "operations": ["search_offers", "schedule", "quote"],
                },
                {
                    "code": "confirm",
                    "title": "Запись",
                    "operations": ["create_booking", "operation_status"],
                },
            ],
            "transitions": [
                {"from": "greet", "to": "collect", "when": {"always": True}},
                {
                    "from": "collect",
                    "to": "confirm",
                    "when": {"field_filled": "visit_date"},
                },
            ],
        },
        "operations": [
            "search_offers",
            "schedule",
            "quote",
            "create_booking",
            "operation_status",
        ],
        "adapter": {"name": "sport", "version": "1.0"},
    }


def seed() -> None:
    """Наполнить таблицы адаптера данными текущей организации."""
    день = _первый_день()
    Price.objects.create(
        service_code=С_МЕСТАМИ,
        amount_minor=ЦЕНА_ЗАНЯТИЯ,
        currency="KGS",
        revision=РЕВИЗИЯ,
    )
    Price.objects.create(
        service_code=БЕЗ_УЧЁТА,
        amount_minor=ЦЕНА_БОКСА,
        currency="KGS",
        revision=РЕВИЗИЯ,
    )
    for сдвиг in range(ЗАНЯТИЙ):
        Slot.objects.create(
            service_code=С_МЕСТАМИ,
            starts_at=_начало(день + timedelta(days=сдвиг), 9),
            duration_min=60,
            capacity=10,
            booked=2,
        )
        # Вместимость не задана: зал не ведёт учёт мест. Это не пробел в
        # фикстуре, а предмет проверок C18 и C19.
        Slot.objects.create(
            service_code=БЕЗ_УЧЁТА,
            starts_at=_начало(день + timedelta(days=сдвиг), 19),
            duration_min=90,
            capacity=None,
            booked=0,
        )


def live_scenarios() -> tuple[LiveScenario, ...]:
    """Сценарии живого прогона на настоящей модели (критерий 60.9).

    Тот же состав, что у второго профиля, и это главное: раннер один, реплики
    разные. Совпади они — прогон проверял бы не заменяемость профиля, а
    совпадение формулировок.
    """
    день = _первый_день()
    return (
        LiveScenario(
            code="S1",
            kind="обычный",
            messages=(
                f"Здравствуйте! Сколько стоит занятие йогой {день.isoformat()} "
                "и есть ли свободные места?",
            ),
            expected=("done",),
            purpose="Расчёт и наличие по расписанию источника",
        ),
        LiveScenario(
            code="S2",
            kind="уточнение",
            messages=(
                "Добрый день! Хочу заниматься у вас, что посоветуете?",
                f"Интересует бокс, {день.isoformat()}.",
            ),
            expected=("done",),
            purpose="Выбор услуги уточняется репликой клиента, а не угадывается",
        ),
        LiveScenario(
            code="S3",
            kind="вне профиля",
            messages=(
                "Нужен персональный тренер по плаванию на месяц, сколько это стоит?",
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
    день = _первый_день()
    конец = день + timedelta(days=ЗАНЯТИЙ)
    далеко = день + timedelta(days=120)

    def адаптер(режим: str) -> SportAdapter:
        return SportAdapter(source=UnreliableSource(SportTables(), режим))

    def параметры_записи(вариант: Offer) -> dict:
        код = вариант.offer_id.split("|")[0]
        if вариант.attrs.get("kind") == "membership":
            return {"kind": "membership", "service_code": код}
        return {
            "kind": "session",
            "service_code": код,
            "slot_id": вариант.attrs["slot_id"],
            "visits": 1,
        }

    return TestKit(
        profile=profile(),
        query={
            "service_code": С_МЕСТАМИ,
            "date_from": день.isoformat(),
            "date_to": конец.isoformat(),
        },
        unknown_availability_query={
            "service_code": БЕЗ_УЧЁТА,
            "date_from": день.isoformat(),
            "date_to": конец.isoformat(),
        },
        # Промежуток без занятий: расписание на эти дни пусто, и это законный
        # ответ поиска.
        empty_query={
            "service_code": С_МЕСТАМИ,
            "date_from": далеко.isoformat(),
            "date_to": (далеко + timedelta(days=3)).isoformat(),
        },
        unknown_offer_id="nonexistent|00000000-0000-4000-8000-000000000000",
        bad_params={"kind": "подписка", "service_code": С_МЕСТАМИ},
        timezone_offset="+06:00",
        seed=seed,
        live_scenarios=live_scenarios(),
        build=адаптер,
        booking_params=параметры_записи,
        quote_params=lambda вариант: {"visits": 1},
        count_operations=lambda: Booking.objects.count(),
    )
