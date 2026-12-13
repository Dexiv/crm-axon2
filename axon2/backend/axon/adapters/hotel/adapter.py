"""Предметный адаптер размещения (К-3, задача R3-60-11).

Первая из двух реализаций предметного порта. Вторая — `sport` — сделана
независимо и проходит тот же контрактный набор: в этом и состоит обещание
работы, что новый вид бизнеса подключается настройкой, а не правкой кода.

Что здесь предметного, то есть чего нет и не может быть в ядре:

* **ночь как единица счёта.** Период считается ночами, а не сутками: заезд
  четвёртого и выезд шестого — это две ночи, а не три дня. Ошибка на единицу
  здесь стоит клиенту лишней ночи в счёте;
* **цена привязана к дате, а не к услуге.** Один и тот же номер в сезон и вне
  сезона стоит разного, поэтому период разбивается на отрезки по действующим
  тарифам, и каждый отрезок даёт свою строку расчёта. Строки нужны проверке
  ответа: правило G1 сверяет и итог, и отдельные позиции;
* **наличие — по каждой ночи.** Номер, свободный в понедельник и занятый во
  вторник, на две ночи не продаётся.

Чего здесь НЕТ нарочно: сборки итога, разбора повтора по ключу идемпотентности,
перевода сбоев в коды и сборки фактов хода. Всё это держит общая часть
(`adapters/common/base.py`), одинаково для любой реализации — иначе два адаптера
разошлись бы в обещаниях контракта, и общий набор тестов перестал бы что-либо
доказывать.

«Минимальный срок размещения» читается из признаков услуги в профиле, а не из
таблицы тарифов, и это осознанное отступление от ТЗ роли R3 (раздел 6.5):
`facts_for_reply` не вправе обращаться к источнику заново (раздел 6.7), а условие
обязано попасть в факты хода. Значит, лежать оно должно там, откуда читается без
источника. Раз условие объявлено — оно и **проверяется**: названный в ответе
минимум, который система тут же нарушает, хуже отсутствия минимума.
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from axon.adapters.common import errors, parsing
from axon.adapters.common.base import DomainAdapterBase, PriceBreakdown, Reservation
from axon.adapters.common.money import line_total
from axon.adapters.common.profile import ProfileSnapshot, Service
from axon.adapters.hotel.source import BookingRequest, HotelTables, RateRow
from axon.core.ports.domain_adapter import (
    AdapterContext,
    AdapterError,
    Capability,
    Money,
    Offer,
    QuoteLine,
)

#: Предел длины размещения. Нужен не бизнесу, а защите: запрос на десять тысяч
#: ночей превратился бы в десять тысяч строк остатка и обращений к базе.
MAX_NIGHTS = 365

#: Предел числа гостей в одном запросе. Колонка в таблице броней двухбайтная, и
#: узнать о превышении надо до записи, а не из ошибки базы после неё.
MAX_GUESTS = 100

#: Образец ссылки на вариант — для сообщения об ошибке разбора.
ОБРАЗЕЦ_ССЫЛКИ = "услуга|заезд|выезд"


class HotelAdapter(DomainAdapterBase):
    """Размещение: подбор, расчёт по ночам, бронь."""

    name = "hotel"
    version = "1.0"

    CAPABILITIES = frozenset(
        {
            Capability.SEARCH_OFFERS,
            Capability.QUOTE,
            Capability.CREATE_BOOKING,
            Capability.OPERATION_STATUS,
        }
    )
    REF_PREFIX = "hotel"

    @classmethod
    def default_source(cls) -> HotelTables:
        return HotelTables()

    # ─────────────────────────── подбор ───────────────────────────

    def _offers(
        self, query: dict, ctx: AdapterContext, профиль: ProfileSnapshot
    ) -> list[Offer]:
        заезд, выезд, гостей = self._период(query, профиль)
        ночи = _ночи(заезд, выезд)
        код = query.get("service_code")
        if код is not None and not isinstance(код, str):
            raise AdapterError(errors.INVALID_PARAMS, "Код услуги задан не строкой")

        варианты: list[Offer] = []
        for услуга in профиль.services:
            if код and услуга.code != код:
                continue
            вместимость = parsing.целое(услуга.attrs.get("capacity"), "capacity")
            if вместимость is not None and гостей > вместимость:
                continue
            # Срок короче минимального — повод не предлагать, а не отказывать:
            # поиск отвечает «подходящего нет», и это законный ответ.
            if len(ночи) < _минимум(услуга):
                continue
            строки = self._строки(услуга, ночи, ctx, профиль)
            if строки is None:
                # Предложить то, чего нельзя посчитать, нельзя: ассистент назвал
                # бы цену, которой никто не назначал.
                continue
            свободно = self._свободно(услуга.code, ночи, ctx)
            варианты.append(
                Offer(
                    offer_id=parsing.ссылка_на_вариант(
                        услуга.code, заезд.isoformat(), выезд.isoformat()
                    ),
                    title=услуга.title,
                    attrs={
                        "nights": len(ночи),
                        "check_in": заезд.isoformat(),
                        "check_out": выезд.isoformat(),
                        "guests": гостей,
                        "capacity": вместимость,
                        # `None` означает «источник не знает», и ноль вместо него
                        # поставить нельзя: ноль — это «мест нет» (АИ-7).
                        "free_units": свободно,
                    },
                    availability_known=свободно is not None,
                )
            )
        return варианты

    def _свободно(
        self, код: str, ночи: tuple[date, ...], ctx: AdapterContext
    ) -> int | None:
        """Сколько единиц свободно во все ночи периода сразу.

        Минимум по ночам, а не сумма и не среднее: номер, свободный в
        понедельник и занятый во вторник, на две ночи не продаётся.

        Если хотя бы по одной ночи строки остатка нет, наличие неизвестно
        **целиком**. Частичное знание о периоде наличия не подтверждает, а
        подставить вместо недостающей ночи ноль или «свободно» значило бы
        выдать за ответ источника то, чего он не говорил (АИ-7).
        """
        остатки = self.source.inventory(код, ночи, ctx)
        if len(остатки) != len(ночи):
            return None
        return min(остатки.values())

    # ─────────────────────────── расчёт ───────────────────────────

    def _breakdown(
        self, offer_id: str, params: dict, ctx: AdapterContext, профиль: ProfileSnapshot
    ) -> PriceBreakdown:
        услуга, ночи = self._вариант(offer_id, профиль)
        строки = self._строки(услуга, ночи, ctx, профиль)
        if строки is None:
            raise AdapterError(
                errors.RATE_NOT_FOUND,
                f"На часть периода {ночи[0]}…{ночи[-1]} тарифа нет ни в "
                f"прейскуранте, ни в запасном прайс-листе профиля",
            )
        return строки

    def _вариант(
        self, offer_id: str, профиль: ProfileSnapshot
    ) -> tuple[Service, tuple[date, ...]]:
        """Разобрать ссылку на вариант: услуга профиля и ночи периода."""
        код, заезд, выезд = self._разобрать(offer_id)
        услуга = профиль.service(код)
        if услуга is None:
            raise AdapterError(
                errors.OFFER_NOT_FOUND,
                f"Профиль не называет услугу {код!r}: считать нечего",
            )
        ночи = _ночи(заезд, выезд)
        минимум = _минимум(услуга)
        if len(ночи) < минимум:
            # Условие объявлено профилем и попадает в факты хода. Принять срок
            # короче — значит подтвердить то, что сам же называешь невозможным.
            raise AdapterError(
                errors.INVALID_PARAMS,
                f"Минимальный срок размещения по услуге {код!r} — {минимум} ноч., "
                f"а запрошено {len(ночи)}",
            )
        return услуга, ночи

    def _строки(
        self,
        услуга: Service,
        ночи: tuple[date, ...],
        ctx: AdapterContext,
        профиль: ProfileSnapshot,
    ) -> PriceBreakdown | None:
        """Разложить период на строки по действующим тарифам.

        Возвращает `None`, если хотя бы одна ночь не покрыта ни тарифом, ни
        запасной ценой профиля. Частичное покрытие — тоже `None`: счёт, в
        котором половина ночей бесплатна, неверен точно так же, как и пустой.
        """
        if not ночи:
            return None
        тарифы = self.source.rates(услуга.code, ночи[0], ночи[-1], ctx)
        запасная = профиль.fallback(услуга.code)
        if запасная is not None and запасная.currency != профиль.currency:
            # Запасная цена несёт валюту своей строки прайс-листа, а не валюту
            # профиля. Разойдись они — и бронь записалась бы на сумму в одной
            # валюте под кодом другой.
            raise AdapterError(
                errors.CURRENCY_MISMATCH,
                f"Запасная цена услуги {услуга.code!r} задана в "
                f"{запасная.currency}, а профиль считает в {профиль.currency}",
            )

        цены: list[tuple[date, Money, RateRow | None]] = []
        for ночь in ночи:
            тариф = _тариф_на(тарифы, ночь, услуга.code)
            if тариф is not None:
                if тариф.currency != профиль.currency:
                    raise AdapterError(
                        errors.CURRENCY_MISMATCH,
                        f"Тариф услуги {услуга.code!r} на {ночь} назначен в "
                        f"{тариф.currency}, а профиль считает в {профиль.currency}: "
                        f"конвертации у адаптера нет",
                    )
                цены.append(
                    (
                        ночь,
                        Money(тариф.amount_minor, тариф.currency, профиль.money_scale),
                        тариф,
                    )
                )
                continue
            if запасная is None:
                return None
            цены.append((ночь, запасная, None))

        строки: list[QuoteLine] = []
        использованы: list[RateRow] = []
        по_профилю = False
        for цена, первая, последняя, тариф in _группы(цены):
            номер = len(строки) + 1
            количество = Decimal((последняя - первая).days + 1)
            строки.append(
                QuoteLine(
                    code=f"{услуга.code}_{номер}",
                    title=(
                        f"{услуга.title}: {первая.isoformat()}…{последняя.isoformat()}"
                    ),
                    qty=количество,
                    unit_price=цена,
                    # Итог строки считает общее правило округления: половина
                    # вверх, до минимальной единицы (см. `common/money.py`).
                    total=line_total(количество, цена),
                )
            )
            if тариф is not None:
                использованы.append(тариф)
            else:
                по_профилю = True

        # Ссылка на источник цены одна, а источников может быть два: часть ночей
        # по прейскуранту, часть по запасной цене профиля. Указывается
        # прейскурант, если он участвовал: именно он меняется, и именно по его
        # ревизии потом восстанавливают, откуда взялась названная сумма.
        if использованы:
            ссылка = f"hotel:rates@r{max(т.revision for т in использованы)}"
        elif по_профилю:
            ссылка = профиль.fallback_ref()
        else:
            ссылка = None

        return PriceBreakdown(
            lines=строки,
            valid_until=_действителен_до(использованы, профиль.timezone),
            source_ref=ссылка,
        )

    # ─────────────────────────── операция ───────────────────────────

    def _reserve(
        self,
        params: dict,
        ctx: AdapterContext,
        профиль: ProfileSnapshot,
        operation_ref: str,
    ) -> Reservation:
        # Вариант называется ссылкой, которую выдал подбор (К-7). Модель не
        # собирает его из частей: собранный заново, он мог бы не совпасть с
        # тем, что ей показали, и клиент получил бы не то, что выбирал.
        ссылка = params.get("offer_id")
        if isinstance(ссылка, str) and ссылка:
            услуга, ночи = self._вариант(ссылка, профиль)
            заезд, выезд = ночи[0], ночи[-1] + timedelta(days=1)
            гостей = parsing.целое(params.get("guests"), "guests", по_умолчанию=1)
        else:
            # Путь без ссылки оставлен для вызовов помимо модели: раннера
            # прогонов, переноса данных, ручной проверки.
            код = params.get("service_code")
            if not isinstance(код, str) or not код:
                raise AdapterError(
                    errors.INVALID_PARAMS,
                    "Нужна ссылка на вариант либо код услуги с датами",
                )
            заезд, выезд, гостей = self._период(params, профиль)
            услуга, ночи = self._вариант(
                parsing.ссылка_на_вариант(код, заезд.isoformat(), выезд.isoformat()),
                профиль,
            )
        if гостей < 1 or гостей > MAX_GUESTS:
            raise AdapterError(
                errors.INVALID_PARAMS,
                f"Гостей {гостей}: допустимо от 1 до {MAX_GUESTS}",
            )

        вместимость = parsing.целое(услуга.attrs.get("capacity"), "capacity")
        if вместимость is not None and гостей > вместимость:
            raise AdapterError(
                errors.INVALID_PARAMS,
                f"Гостей {гостей}, а вместимость услуги {услуга.code!r} — {вместимость}",
            )

        строки = self._строки(услуга, ночи, ctx, профиль)
        if строки is None:
            # Бронь без цены записывать нельзя: сотруднику достанется запись, по
            # которой невозможно выставить счёт.
            raise AdapterError(
                errors.RATE_NOT_FOUND,
                f"На период {заезд}…{выезд} цены нет: бронь не записывается",
            )
        итог = self._итог(строки, профиль)

        запись = self.source.reserve(
            BookingRequest(
                service_code=услуга.code,
                check_in=заезд,
                check_out=выезд,
                guests=гостей,
                operation_ref=operation_ref,
                idempotency_key=str(ctx.idempotency_key),
                amount_minor=итог.amount_minor,
                currency=итог.currency,
                nights=ночи,
            ),
            ctx,
        )
        return Reservation(state=запись["booking_state"], payload=запись)

    def _operation(self, operation_ref: str, ctx: AdapterContext) -> dict | None:
        return self.source.operation(operation_ref, ctx)

    def _operation_by_key(self, key: str, ctx: AdapterContext) -> dict | None:
        return self.source.operation_by_key(key, ctx)

    def _offer_id_of(self, запись: dict) -> str | None:
        """Ссылка на вариант, восстановленная из записи брони.

        Именно из записи, а не из параметров запроса: повтор по ключу обязан
        указывать на то, что в источнике лежит, даже если его позвали с другими
        датами.
        """
        код = запись.get("service_code")
        заезд = запись.get("check_in")
        выезд = запись.get("check_out")
        if not (isinstance(код, str) and isinstance(заезд, str) and isinstance(выезд, str)):
            return None
        return parsing.ссылка_на_вариант(код, заезд, выезд)

    # ─────────────────────────── факты ───────────────────────────

    def _conditions(self, turn_context: dict, профиль: ProfileSnapshot) -> list[str]:
        условия = super()._conditions(turn_context, профиль)
        for расчёт in turn_context.get("quotes") or []:
            код = (расчёт.offer_id or "").split(parsing.РАЗДЕЛИТЕЛЬ)[0]
            услуга = профиль.service(код)
            if услуга is None:
                continue
            минимум = _минимум(услуга)
            if минимум > 1:
                условия.append(f"Минимальный срок размещения: {минимум} ноч.")
        return условия

    def _sold_out(self, offers: list[Offer]) -> set[str]:
        """Варианты, по которым источник прямо сказал «мест нет».

        Ноль свободных единиц при известном остатке — это именно ответ
        источника, а не неизвестность, и в фактах он обязан стать `False`.
        """
        return {
            в.offer_id
            for в in offers
            if в.availability_known and в.attrs.get("free_units") == 0
        }

    # ─────────────────────────── разбор входа ───────────────────────────

    def _период(self, данные: dict, профиль: ProfileSnapshot) -> tuple[date, date, int]:
        заезд = parsing.дата(данные.get("check_in"), "check_in")
        выезд = parsing.дата(данные.get("check_out"), "check_out")
        _проверить_период(заезд, выезд)
        сегодня = datetime.now(ZoneInfo(профиль.timezone)).date()
        if заезд < сегодня:
            # «Сегодня» берётся в поясе профиля, а не сервера (АИ-9): в Бишкеке
            # уже завтра, когда в UTC ещё вчера, и заезд «сегодня» отвергался бы
            # как прошедший.
            raise AdapterError(
                errors.INVALID_PARAMS, f"Заезд {заезд} в прошлом: сегодня {сегодня}"
            )
        гостей = parsing.целое(данные.get("guests"), "guests", по_умолчанию=1)
        if гостей < 1 or гостей > MAX_GUESTS:
            raise AdapterError(
                errors.INVALID_PARAMS,
                f"Гостей {гостей}: допустимо от 1 до {MAX_GUESTS}",
            )
        return заезд, выезд, гостей

    def _разобрать(self, offer_id: str) -> tuple[str, date, date]:
        код, заезд, выезд = parsing.части_ссылки(offer_id, 3, ОБРАЗЕЦ_ССЫЛКИ)
        первая = parsing.дата(заезд, "check_in")
        последняя = parsing.дата(выезд, "check_out")
        # Проверка периода стоит и здесь, а не только в `_период`: ссылка на
        # вариант приходит строкой снаружи, и «услуга|2000-01-01|9999-12-31»
        # иначе развернулась бы в три миллиона дат до первой же проверки.
        _проверить_период(первая, последняя)
        return код, первая, последняя


# ─────────────────────────── вспомогательное ───────────────────────────


def _проверить_период(заезд: date, выезд: date) -> None:
    """Период обязан содержать хотя бы одну ночь и не быть бесконечным."""
    if выезд <= заезд:
        # Ноль ночей — негодный период, а не отсутствующий тариф. Без этой
        # проверки расчёт отвечал бы `RATE_NOT_FOUND`: ночей нет, значит и цены
        # не нашлось. Код отказа назвал бы следствие вместо причины, и чинить
        # стали бы прейскурант.
        raise AdapterError(
            errors.INVALID_PARAMS,
            f"Выезд {выезд} не позже заезда {заезд}: ночей в таком периоде ноль",
        )
    if (выезд - заезд).days > MAX_NIGHTS:
        raise AdapterError(
            errors.INVALID_PARAMS,
            f"Период длиннее {MAX_NIGHTS} ночей не обслуживается",
        )


def _минимум(услуга: Service) -> int:
    """Минимальный срок размещения по признакам услуги; по умолчанию одна ночь."""
    значение = услуга.attrs.get("min_nights")
    if isinstance(значение, bool) or not isinstance(значение, int) or значение < 1:
        return 1
    return значение


def _ночи(заезд: date, выезд: date) -> tuple[date, ...]:
    """Ночи периода. Ночь принадлежит дате заезда, выезд не оплачивается."""
    количество = (выезд - заезд).days
    return tuple(заезд + timedelta(days=сдвиг) for сдвиг in range(количество))


def _тариф_на(тарифы: list[RateRow], ночь: date, код: str) -> RateRow | None:
    """Тариф, действующий в эту ночь. Два сразу — дефект прейскуранта."""
    подходят = [т for т in тарифы if т.period_start <= ночь <= т.period_end]
    if len(подходят) > 1:
        # Выбрать «первый по порядку» значило бы поставить цену в зависимость от
        # порядка строк в таблице, то есть от случайности. Клиент и сотрудник
        # увидели бы разные суммы, и объяснить разницу было бы нечем.
        raise AdapterError(
            errors.RATE_AMBIGUOUS,
            f"На {ночь} по услуге {код!r} действуют {len(подходят)} тарифа сразу: "
            f"периоды в прейскуранте пересекаются",
        )
    return подходят[0] if подходят else None


def _группы(
    цены: list[tuple[date, Money, RateRow | None]],
) -> list[tuple[Money, date, date, RateRow | None]]:
    """Склеить подряд идущие ночи с одинаковой ценой в отрезки.

    Склейка нужна человеку: счёт «3 ночи по 2500» читается, а тридцать строк по
    одной ночи — нет. Разные цены внутри периода при этом остаются разными
    строками, иначе смена тарифа в середине срока исчезла бы из счёта.
    """
    группы: list[tuple[Money, date, date, RateRow | None]] = []
    for ночь, цена, тариф in цены:
        if группы and группы[-1][0] == цена and группы[-1][2] == ночь - timedelta(days=1):
            цена_группы, первая, _, тариф_группы = группы[-1]
            группы[-1] = (цена_группы, первая, ночь, тариф_группы or тариф)
        else:
            группы.append((цена, ночь, ночь, тариф))
    return группы


def _действителен_до(тарифы: list[RateRow], пояс: str) -> str | None:
    """Докуда действует расчёт: до конца ближайшего заканчивающегося тарифа.

    Если период посчитан по запасной цене профиля, срока нет: цену в профиле
    назначил человек, и сама по себе она не истекает. `None` здесь — честное
    «источник срока не сообщает», а не «действует вечно».
    """
    if not тарифы:
        return None
    конец = min(т.period_end for т in тарифы)
    return datetime.combine(конец, time(23, 59, 59), tzinfo=ZoneInfo(пояс)).isoformat()
