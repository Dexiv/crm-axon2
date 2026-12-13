"""Предметный адаптер занятий и абонементов (К-3, задача R3-60-12).

Вторая реализация предметного порта. Она и есть доказательство заменяемости:
общая часть, реестр, ядро и контрактный набор при её появлении не правились —
добавились пакет и строка в списке приложений (критерий 60.5).

Чем эта область отличается от первой, и почему различие существенно:

* **время, а не срок.** Занятие — это конкретный слот расписания, и мест на
  вторник 19:00 ровно столько, сколько их на вторник 19:00. Поэтому вариант
  здесь — слот, а не период;
* **абонемент — услуга без времени.** У него нет слота, нет вместимости и нет
  подтверждаемого наличия: он не «свободен» и не «занят». Заявка на него
  принимается, а дальше её ведёт сотрудник — оплата и активация в объём работы
  не входят (ТЗ 6.4);
* **вместимость бывает неизвестна.** Зал, не ведущий учёт мест, отвечает «не
  знаю», и это обязано дойти до проверки ответа как неизвестность, а не как
  «свободно» (АИ-7, АИ-13);
* **скидка — отдельная строка расчёта.** Вычесть её из цены молча значило бы
  показать клиенту сумму, которую он не может проверить, а правилу G1 — сумму,
  которую оно не сможет сверить со строками.

Возможность `SCHEDULE` — это тот же поиск с `kind = "schedule"`: упорядоченный
список занятий без расчёта цены. Отдельного метода контракт К-3 для неё не
заводит, и выдумывать его сверх замороженного контракта нельзя.
"""

from __future__ import annotations

import uuid
from datetime import datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from axon.adapters.common import errors, parsing
from axon.adapters.common.base import (
    KIND_SCHEDULE,
    DomainAdapterBase,
    PriceBreakdown,
    Reservation,
)
from axon.adapters.common.money import line_total
from axon.adapters.common.profile import ProfileSnapshot, Service
from axon.adapters.sport.source import BookingRequest, SlotNotFound, SportTables
from axon.core.ports.domain_adapter import (
    AdapterContext,
    AdapterError,
    Capability,
    Money,
    Offer,
    QuoteLine,
)

#: Хвост ссылки на вариант-абонемент: времени у него нет, поэтому и слота нет.
АБОНЕМЕНТ = "membership"

#: Единицы услуг, которые адаптер умеет обслуживать. Берутся из `services[].unit`
#: профиля: ядро про них не знает и знать не должно (АИ-1).
ЕДИНИЦА_ЗАНЯТИЯ = "session"
ЕДИНИЦА_АБОНЕМЕНТА = "membership"

#: Части суток в часах пояса профиля. Границы заданы здесь, а не в запросе:
#: «утро» обязано означать одно и то же во всех обращениях.
ЧАСТИ_СУТОК = {
    "morning": (6, 12),
    "day": (12, 18),
    "evening": (18, 24),
}

#: Насколько вперёд смотрит расписание по умолчанию.
ОКНО_ДНЕЙ = 14

#: Предел запрашиваемого промежутка. Не правило зала, а защита: запрос на год
#: расписания — это год строк в ответе.
MAX_WINDOW_DAYS = 140

#: Образец ссылки на вариант — для сообщения об ошибке разбора.
ОБРАЗЕЦ_ССЫЛКИ = "услуга|занятие либо услуга|membership"

#: Предел посещений в одной записи. Защита, а не правило зала: запрос на
#: миллион посещений превратился бы в миллион в поле `booked`.
MAX_VISITS = 100


class SportAdapter(DomainAdapterBase):
    """Занятия и абонементы: расписание, расчёт, запись."""

    name = "sport"
    version = "1.0"

    CAPABILITIES = frozenset(
        {
            Capability.SEARCH_OFFERS,
            Capability.QUOTE,
            Capability.CREATE_BOOKING,
            Capability.OPERATION_STATUS,
            Capability.SCHEDULE,
        }
    )
    REF_PREFIX = "sport"

    @classmethod
    def default_source(cls) -> SportTables:
        return SportTables()

    # ─────────────────────────── подбор ───────────────────────────

    def _offers(
        self, query: dict, ctx: AdapterContext, профиль: ProfileSnapshot
    ) -> list[Offer]:
        код = query.get("service_code")
        if код is not None and not isinstance(код, str):
            raise AdapterError(errors.INVALID_PARAMS, "Код услуги задан не строкой")
        с, по = self._промежуток(query, профиль)
        часть = self._часть_суток(query)
        расписание = query.get("kind") == KIND_SCHEDULE

        пояс = ZoneInfo(профиль.timezone)
        сейчас = datetime.now(пояс)
        варианты: list[Offer] = []
        # Цена читается один раз на услугу, а не на каждое занятие: расписание
        # на две недели — это десятки слотов, и запрос цены на каждый превратил
        # бы один поиск в полсотни обращений к базе.
        цены: dict[str, tuple[Money, str] | None] = {}

        for слот in self.source.slots(код, с, по, ctx):
            услуга = профиль.service(слот.service_code)
            if услуга is None or услуга.unit != ЕДИНИЦА_ЗАНЯТИЯ:
                # Профиль — источник ассортимента. Занятие по услуге, которой в
                # профиле нет, предлагать нельзя: организация её не объявляла.
                continue
            начало = слот.starts_at.astimezone(пояс)
            # Начавшееся занятие — не вариант. Промежуток поиска начинается с
            # полуночи, поэтому в него попадает и то, что уже прошло: предложить
            # его значило бы записать клиента в прошлое.
            if начало <= сейчас:
                continue
            if часть is not None and not _в_части_суток(начало, часть):
                continue
            if not расписание:
                # Расписание спрашивают без расчёта цены (К-3, возможность
                # SCHEDULE), поэтому занятие без цены из него не исчезает: вопрос
                # «когда занятия» к цене отношения не имеет.
                if услуга.code not in цены:
                    цены[услуга.code] = self._цена(услуга, ctx, профиль)
                if цены[услуга.code] is None:
                    continue
            варианты.append(
                Offer(
                    offer_id=self._ссылка(услуга.code, слот.slot_id),
                    title=f"{услуга.title}: {начало.strftime('%d.%m %H:%M')}",
                    attrs={
                        "kind": ЕДИНИЦА_ЗАНЯТИЯ,
                        "slot_id": слот.slot_id,
                        # Время — в поясе профиля со смещением (АИ-9).
                        "start": начало.isoformat(),
                        "duration_min": слот.duration_min,
                        # `None` значит «учёт мест не ведётся». Ноль означал бы
                        # «мест нет» — ответ, которого источник не давал.
                        "free_places": слот.free_places,
                    },
                    availability_known=слот.capacity_known,
                )
            )

        if not расписание:
            варианты += self._абонементы(код, ctx, профиль)
        return варианты

    def _абонементы(
        self, код: str | None, ctx: AdapterContext, профиль: ProfileSnapshot
    ) -> list[Offer]:
        """Абонементы как варианты без времени.

        `availability_known = False` здесь не пробел в данных, а свойство
        предмета: у абонемента нет ни слота, ни мест, поэтому «свободен» о нём
        сказать нельзя в принципе.
        """
        варианты = []
        for услуга in профиль.services:
            if услуга.unit != ЕДИНИЦА_АБОНЕМЕНТА or (код and услуга.code != код):
                continue
            if self._цена(услуга, ctx, профиль) is None:
                continue
            варианты.append(
                Offer(
                    offer_id=self._ссылка(услуга.code, АБОНЕМЕНТ),
                    title=услуга.title,
                    attrs={
                        "kind": ЕДИНИЦА_АБОНЕМЕНТА,
                        "visits": parsing.целое(услуга.attrs.get("visits"), "visits"),
                        "valid_days": parsing.целое(
                            услуга.attrs.get("valid_days"), "valid_days"
                        ),
                        "free_places": None,
                    },
                    availability_known=False,
                )
            )
        return варианты

    # ─────────────────────────── расчёт ───────────────────────────

    def _breakdown(
        self, offer_id: str, params: dict, ctx: AdapterContext, профиль: ProfileSnapshot
    ) -> PriceBreakdown:
        код, хвост = self._разобрать(offer_id)
        услуга = профиль.service(код)
        if услуга is None:
            raise AdapterError(
                errors.OFFER_NOT_FOUND,
                f"Профиль не называет услугу {код!r}: считать нечего",
            )
        # Хвост ссылки обязан соответствовать единице услуги. Иначе занятие,
        # названное абонементом, посчиталось бы со скидкой абонемента, а
        # абонемент со ссылкой на занятие — по цене разового посещения. Расчёт
        # разошёлся бы с тем, что примет запись, — худший вид расхождения:
        # клиенту названа одна цена, а оформлено другое.
        ожидается = АБОНЕМЕНТ if услуга.unit == ЕДИНИЦА_АБОНЕМЕНТА else "занятие"
        if (хвост == АБОНЕМЕНТ) != (услуга.unit == ЕДИНИЦА_АБОНЕМЕНТА):
            raise AdapterError(
                errors.OFFER_NOT_FOUND,
                f"Услуга {код!r} продаётся единицей {услуга.unit!r}, а ссылка "
                f"указывает на {хвост!r}: ожидается {ожидается!r}",
            )
        if хвост != АБОНЕМЕНТ:
            _проверить_ссылку_на_занятие(хвост)
        цена = self._цена(услуга, ctx, профиль)
        if цена is None:
            raise AdapterError(
                errors.RATE_NOT_FOUND,
                f"Цены услуги {код!r} нет ни у источника, ни в запасном "
                f"прайс-листе профиля: называть сумму не на чем",
            )
        сумма, ссылка_на_источник = цена
        if сумма.currency != профиль.currency:
            raise AdapterError(
                errors.CURRENCY_MISMATCH,
                f"Цена услуги {код!r} назначена в {сумма.currency}, а профиль "
                f"считает в {профиль.currency}: конвертации у адаптера нет",
            )

        if хвост == АБОНЕМЕНТ:
            строки = self._строки_абонемента(услуга, сумма, профиль)
        else:
            строки = self._строки_занятия(услуга, сумма, params)

        return PriceBreakdown(
            lines=строки,
            # Источник срока действия цены не сообщает, и выдумывать его нельзя:
            # `None` — это честное «не знаю», а дата «с потолка» стала бы
            # условием, которого никто не обещал.
            valid_until=None,
            source_ref=ссылка_на_источник,
        )

    def _строки_занятия(
        self, услуга: Service, цена: Money, params: dict
    ) -> list[QuoteLine]:
        посещений = parsing.целое(params.get("visits"), "visits", по_умолчанию=1)
        if посещений < 1 or посещений > MAX_VISITS:
            raise AdapterError(
                errors.INVALID_PARAMS,
                f"Посещений {посещений}: допустимо от 1 до {MAX_VISITS}",
            )
        количество = Decimal(посещений)
        return [
            QuoteLine(
                code=f"{услуга.code}_{ЕДИНИЦА_ЗАНЯТИЯ}",
                title=f"{услуга.title}: посещений {посещений}",
                qty=количество,
                unit_price=цена,
                total=line_total(количество, цена),
            )
        ]

    def _строки_абонемента(
        self, услуга: Service, цена: Money, профиль: ProfileSnapshot
    ) -> list[QuoteLine]:
        один = Decimal(1)
        строки = [
            QuoteLine(
                code=f"{услуга.code}_{ЕДИНИЦА_АБОНЕМЕНТА}",
                title=услуга.title,
                qty=один,
                unit_price=цена,
                total=line_total(один, цена),
            )
        ]
        скидка = parsing.целое(услуга.attrs.get("discount_minor"), "discount_minor")
        if скидка:
            if скидка < 0:
                raise AdapterError(
                    errors.INVALID_PARAMS,
                    f"Скидка услуги {услуга.code!r} задана отрицательной: "
                    f"наценка оформляется ценой, а не скидкой со знаком",
                )
            if скидка > цена.amount_minor:
                # Иначе итог ушёл бы в минус, то есть зал оказался бы должен
                # клиенту. Это ошибка в профиле, и показывать её надо отказом, а
                # не нулевым счётом.
                raise AdapterError(
                    errors.INVALID_PARAMS,
                    f"Скидка {скидка} больше цены {цена.amount_minor}: "
                    f"итог стал бы отрицательным",
                )
            скидка_суммой = Money(-скидка, цена.currency, цена.scale)
            строки.append(
                QuoteLine(
                    code=f"{услуга.code}_discount",
                    title="Скидка",
                    qty=один,
                    unit_price=скидка_суммой,
                    total=line_total(один, скидка_суммой),
                )
            )
        return строки

    def _цена(
        self, услуга: Service, ctx: AdapterContext, профиль: ProfileSnapshot
    ) -> tuple[Money, str] | None:
        """Цена услуги и ссылка на её источник. `None` — цены нет нигде.

        Порядок источников: сперва прейскурант адаптера, затем запасной
        прайс-лист профиля. Подставлять ноль, когда нет ни того ни другого,
        нельзя — ассистент назовёт сумму, которой никто не назначал.
        """
        строка = self.source.price(услуга.code, ctx)
        if строка is not None:
            return (
                Money(строка.amount_minor, строка.currency, профиль.money_scale),
                f"sport:prices@r{строка.revision}",
            )
        запасная = профиль.fallback(услуга.code)
        if запасная is not None:
            return запасная, профиль.fallback_ref()
        return None

    # ─────────────────────────── операция ───────────────────────────

    def _reserve(
        self,
        params: dict,
        ctx: AdapterContext,
        профиль: ProfileSnapshot,
        operation_ref: str,
    ) -> Reservation:
        # Вариант называется ссылкой, которую выдал подбор (К-7): по ней
        # восстанавливаются и услуга, и занятие, и вид записи.
        ссылка = params.get("offer_id")
        if isinstance(ссылка, str) and ссылка and not params.get("kind"):
            код_из_ссылки, хвост = self._разобрать(ссылка)
            услуга_ссылки = профиль.service(код_из_ссылки)
            if услуга_ссылки is None:
                raise AdapterError(
                    errors.OFFER_NOT_FOUND,
                    f"Профиль не называет услугу {код_из_ссылки!r}",
                )
            params = {
                **params,
                "kind": услуга_ссылки.unit,
                "service_code": код_из_ссылки,
                **({"slot_id": хвост} if хвост != АБОНЕМЕНТ else {}),
            }

        вид = params.get("kind")
        if вид not in (ЕДИНИЦА_ЗАНЯТИЯ, ЕДИНИЦА_АБОНЕМЕНТА):
            raise AdapterError(
                errors.INVALID_PARAMS,
                f"Вид записи {вид!r} неизвестен: допустимы "
                f"{ЕДИНИЦА_ЗАНЯТИЯ!r} и {ЕДИНИЦА_АБОНЕМЕНТА!r}",
            )
        код = params.get("service_code")
        if not isinstance(код, str) or not код:
            raise AdapterError(errors.INVALID_PARAMS, "Код услуги обязателен")
        услуга = профиль.service(код)
        if услуга is None:
            raise AdapterError(
                errors.OFFER_NOT_FOUND, f"Профиль не называет услугу {код!r}"
            )
        if услуга.unit != вид:
            raise AdapterError(
                errors.INVALID_PARAMS,
                f"Услуга {код!r} продаётся единицей {услуга.unit!r}, "
                f"а записывают как {вид!r}",
            )

        слот = None
        if вид == ЕДИНИЦА_ЗАНЯТИЯ:
            слот = params.get("slot_id")
            if not isinstance(слот, str) or not слот:
                raise AdapterError(
                    errors.INVALID_PARAMS,
                    "Для записи на занятие нужна ссылка на занятие расписания",
                )
            _проверить_ссылку_на_занятие(слот)

        ссылка = parsing.ссылка_на_вариант(код, слот or АБОНЕМЕНТ)
        разбивка = self._breakdown(ссылка, params, ctx, профиль)
        итог = self._итог(разбивка, профиль)
        посещений = parsing.целое(params.get("visits"), "visits", по_умолчанию=1)

        try:
            запись = self.source.reserve(
                BookingRequest(
                    kind=вид,
                    service_code=код,
                    slot_id=слот,
                    visits=посещений if вид == ЕДИНИЦА_ЗАНЯТИЯ else 1,
                    operation_ref=operation_ref,
                    idempotency_key=str(ctx.idempotency_key),
                    amount_minor=итог.amount_minor,
                    currency=итог.currency,
                ),
                ctx,
            )
        except SlotNotFound as отказ:
            raise AdapterError(errors.OFFER_NOT_FOUND, str(отказ)) from отказ

        return Reservation(state=запись["booking_state"], payload=запись)

    def _operation(self, operation_ref: str, ctx: AdapterContext) -> dict | None:
        return self.source.operation(operation_ref, ctx)

    def _operation_by_key(self, key: str, ctx: AdapterContext) -> dict | None:
        return self.source.operation_by_key(key, ctx)

    def _offer_id_of(self, запись: dict) -> str | None:
        """Ссылка на вариант, восстановленная из записи.

        Из записи, а не из параметров запроса: повтор по ключу обязан указывать
        на то, что лежит в источнике, даже если его позвали с другой ссылкой.
        """
        код = запись.get("service_code")
        if not isinstance(код, str) or not код:
            return None
        занятие = запись.get("slot_id")
        хвост = занятие if isinstance(занятие, str) and занятие else АБОНЕМЕНТ
        return parsing.ссылка_на_вариант(код, хвост)

    # ─────────────────────────── факты ───────────────────────────

    def _conditions(self, turn_context: dict, профиль: ProfileSnapshot) -> list[str]:
        условия = super()._conditions(turn_context, профиль)
        for расчёт in turn_context.get("quotes") or []:
            услуга = профиль.service(self._разобрать_мягко(расчёт.offer_id))
            if услуга is None or услуга.unit != ЕДИНИЦА_АБОНЕМЕНТА:
                continue
            посещений = parsing.целое(услуга.attrs.get("visits"), "visits")
            срок = parsing.целое(услуга.attrs.get("valid_days"), "valid_days")
            if посещений and срок:
                условия.append(
                    f"Абонемент: {посещений} посещений, срок {срок} дн."
                )
        return условия

    def _sold_out(self, offers: list[Offer]) -> set[str]:
        return {
            в.offer_id
            for в in offers
            if в.availability_known and в.attrs.get("free_places") == 0
        }

    # ─────────────────────────── разбор входа ───────────────────────────

    def _промежуток(
        self, данные: dict, профиль: ProfileSnapshot
    ) -> tuple[datetime, datetime]:
        """Границы поиска, посчитанные из дат в поясе профиля (АИ-9)."""
        пояс = ZoneInfo(профиль.timezone)
        сегодня = datetime.now(пояс).date()
        с = parsing.дата(данные.get("date_from"), "date_from", по_умолчанию=сегодня)
        по = parsing.дата(
            данные.get("date_to"),
            "date_to",
            по_умолчанию=с + timedelta(days=ОКНО_ДНЕЙ),
        )
        if по < с:
            raise AdapterError(
                errors.INVALID_PARAMS, f"Конец промежутка {по} раньше начала {с}"
            )
        if (по - с).days > MAX_WINDOW_DAYS:
            raise AdapterError(
                errors.INVALID_PARAMS,
                f"Промежуток длиннее {MAX_WINDOW_DAYS} дней не обслуживается",
            )
        return (
            datetime.combine(с, time.min, tzinfo=пояс),
            datetime.combine(по, time.max, tzinfo=пояс),
        )

    def _часть_суток(self, данные: dict) -> str | None:
        часть = данные.get("part_of_day")
        if часть is None:
            return None
        if часть not in ЧАСТИ_СУТОК:
            raise AdapterError(
                errors.INVALID_PARAMS,
                f"Часть суток {часть!r} неизвестна: есть {sorted(ЧАСТИ_СУТОК)}",
            )
        return часть

    def _ссылка(self, код: str, хвост: str) -> str:
        return parsing.ссылка_на_вариант(код, хвост)

    def _разобрать(self, offer_id: str) -> tuple[str, str]:
        код, хвост = parsing.части_ссылки(offer_id, 2, ОБРАЗЕЦ_ССЫЛКИ)
        return код, хвост

    def _разобрать_мягко(self, offer_id: str) -> str:
        return (offer_id or "").split(parsing.РАЗДЕЛИТЕЛЬ)[0]


# ─────────────────────────── вспомогательное ───────────────────────────


def _проверить_ссылку_на_занятие(значение: str) -> None:
    """Ссылка на занятие — это идентификатор строки расписания.

    Проверяется до обращения к базе: строка, не являющаяся идентификатором,
    вызвала бы ошибку преобразования типа внутри запроса, а наружу ушла бы как
    внутренний сбой — вместо понятного «такого занятия нет».
    """
    try:
        uuid.UUID(значение)
    except (ValueError, AttributeError, TypeError) as сбой:
        raise AdapterError(
            errors.OFFER_NOT_FOUND,
            f"Ссылка на занятие {значение!r} не похожа на занятие расписания",
        ) from сбой


def _в_части_суток(начало: datetime, часть: str) -> bool:
    с, по = ЧАСТИ_СУТОК[часть]
    return с <= начало.hour < по
