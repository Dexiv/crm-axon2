"""Контрактный набор предметного адаптера: C01–C23 (К-3, критерий 60.6).

Это главный тест гейта 60 % и, пожалуй, всей работы: он проверяет не «работает
ли гостиница», а **заменяемость** — что любая реализация предметного порта
держит одни и те же обещания. Тест, написанный под конкретный адаптер,
заменяемости не доказывает, поэтому набор здесь один, а параметризуется он
реестром.

Как читать номера. C01…C23 — это проверки из раздела 6.9 ТЗ роли R3; номер
стоит в имени теста, чтобы протокол испытаний и код сходились без пересказа.

Пропусков (`skip`) в наборе нет нарочно, и ожидаемых падений тоже: и то и
другое означало бы, что реализация контракту не удовлетворяет, а набор это
скрывает. Если проверка неприменима — значит адаптер не заявил возможность, и
тогда от него требуется отказ `NOT_SUPPORTED`, а не молчание.
"""

from __future__ import annotations

import re
from copy import deepcopy
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

import pytest

from axon.adapters.common import errors
from axon.adapters.common.testkit import (
    MODE_TIMEOUT_THEN_FAILED,
    MODE_TIMEOUT_THEN_OK,
    MODE_UNAVAILABLE,
)
from axon.adapters.registry import AdapterUnavailable, registry
from axon.core.ports.domain_adapter import (
    AdapterError,
    BaseDomainAdapter,
    Capability,
    Money,
    Offer,
    OperationResult,
    OperationStatusCode,
    Quote,
)
from axon.core.tenancy import TenantIsolationViolation, organization_scope

pytestmark = pytest.mark.django_db

#: Сколько реализаций обязано быть в реестре к гейту 60 % (критерий 60.6).
РЕАЛИЗАЦИЙ_К_ГЕЙТУ_60 = 2

#: Строка похожа на момент времени: дата, «T», время. Дата без времени смещения
#: не несёт и под правило АИ-9 не подпадает. «Z» (то есть UTC) законным ответом
#: здесь не считается: профиль задаёт пояс организации, и время в её поясе —
#: это и есть требование АИ-9. Принимай «Z» — и проверка перестала бы ловить
#: ровно то, ради чего написана.
МОМЕНТ_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T")


# ─────────────────────────── общие помощники ───────────────────────────


def _обойти(значение: Any, путь: str = "") -> list[tuple[str, Any]]:
    """Все листья графа DTO с путями до них.

    Нужен двум проверкам: «нигде нет float» (C22) и «время со смещением» (C21).
    Обход общий, потому что обе проверки — про граф целиком, а не про отдельные
    поля: поле, о котором забыли, и есть то, что они должны находить.
    """
    листья: list[tuple[str, Any]] = []
    if hasattr(значение, "__dataclass_fields__"):
        for имя in значение.__dataclass_fields__:
            листья += _обойти(getattr(значение, имя), f"{путь}.{имя}")
    elif isinstance(значение, dict):
        for ключ, вложенное in значение.items():
            листья += _обойти(ключ, f"{путь}[ключ]")
            листья += _обойти(вложенное, f"{путь}[{ключ!r}]")
    elif isinstance(значение, (list, tuple, set, frozenset)):
        for номер, вложенное in enumerate(значение):
            листья += _обойти(вложенное, f"{путь}[{номер}]")
    else:
        листья.append((путь or ".", значение))
    return листья


def _без_float(значение: Any, что: str) -> None:
    плавающие = [
        (путь, лист) for путь, лист in _обойти(значение, что) if isinstance(лист, float)
    ]
    assert not плавающие, (
        f"В графе {что} есть числа с плавающей точкой: {плавающие[:3]}. "
        f"Деньги и количества хранятся целым или Decimal (АИ-8)"
    )


def _моменты_со_смещением(значение: Any, что: str, смещение: str) -> None:
    плохие = [
        (путь, лист)
        for путь, лист in _обойти(значение, что)
        if isinstance(лист, str)
        and МОМЕНТ_RE.match(лист)
        and not лист.endswith(смещение)
    ]
    assert not плохие, (
        f"В {что} есть моменты времени без ожидаемого смещения {смещение}: "
        f"{плохие[:3]}. Время отдаётся в поясе профиля (АИ-9)"
    )


def _проба(возможность: Capability, стенд, адаптер: BaseDomainAdapter, ctx) -> Any:
    """Обратиться к адаптеру за указанной возможностью.

    Таблица проб общая для всех адаптеров: имена возможностей заданы контрактом
    К-3, а чем именно их подтвердить — данными набора.
    """
    kit = стенд.kit
    if возможность is Capability.SEARCH_OFFERS:
        return адаптер.search_offers(kit.query, ctx)
    if возможность is Capability.SCHEDULE:
        return адаптер.search_offers({**kit.query, "kind": "schedule"}, ctx)

    assert Capability.SEARCH_OFFERS in адаптер.capabilities(), (
        "контроль не пройден: проверить остальные возможности не на чем — "
        "адаптер не умеет искать варианты, а значит получить вариант неоткуда"
    )
    if возможность is Capability.QUOTE:
        вариант = стенд.первый_вариант(адаптер, ctx)
        return адаптер.quote(вариант.offer_id, kit.quote_params(вариант), ctx)
    if возможность is Capability.CREATE_BOOKING:
        вариант = стенд.первый_вариант(адаптер, ctx)
        return адаптер.create_booking(kit.booking_params(вариант), ctx)
    if возможность is Capability.OPERATION_STATUS:
        return адаптер.operation_status(адаптер.operation_ref_for("нет-такой"), ctx)
    raise AssertionError(
        f"контроль не пройден: для возможности {возможность} нет пробы. "
        f"Возможность добавили в К-3, а в контрактный набор — нет"
    )


def _отказ_не_поддержано(исход: Any) -> bool:
    """Отказ «не поддерживается» в любой из двух законных форм.

    Чтение отвечает исключением с кодом, операция — результатом с кодом: у
    операции есть исход, у чтения его нет. Обе формы равноправны, и контрактный
    набор принимает обе.
    """
    if isinstance(исход, OperationResult):
        return (
            исход.status is OperationStatusCode.FAILED
            and исход.error_code == errors.NOT_SUPPORTED
        )
    return False


# ─────────────────────── C00: сторож самого набора ───────────────────────


def test_c00_в_реестре_есть_обе_реализации():
    """Пустой реестр дал бы ноль проверок, то есть зелёный прогон ни о чём.

    Проверка не параметризована нарочно: она следит за самим набором, а не за
    реализацией. Без неё удаление адаптера из настроек выглядело бы как
    успешная сборка.
    """
    пары = registry.available()
    assert len(пары) >= РЕАЛИЗАЦИЙ_К_ГЕЙТУ_60, (
        f"В реестре {len(пары)} адаптеров: {пары}. Критерий 60.6 требует двух "
        f"реализаций, иначе заменяемость доказывать не на чем"
    )


# ─────────────────────────── C01–C02: реестр ───────────────────────────


def test_c01_имя_версия_и_фабрика(стенд):
    имя, версия = стенд.реализация
    assert имя and версия, "имя и версия — то, по чему адаптер находится в реестре"

    адаптер = registry.create(имя, версия)
    assert isinstance(адаптер, BaseDomainAdapter)
    assert (адаптер.name, адаптер.version) == (имя, версия)

    with pytest.raises(AdapterUnavailable) as отказ:
        registry.create(имя, f"{версия}9")
    assert отказ.value.code == "E_ADAPTER_UNAVAILABLE"


def test_c02_заявленное_работает_незаявленное_отказывает(стенд_a):
    адаптер = стенд_a.адаптер()
    ctx = стенд_a.контекст(key="c02")
    возможности = адаптер.capabilities()

    assert возможности, "адаптер без возможностей не может обслужить ни один профиль"
    assert возможности <= set(Capability), (
        f"возможности вне перечня К-3: {возможности - set(Capability)}"
    )

    for возможность in Capability:
        if возможность in возможности:
            исход = _проба(возможность, стенд_a, адаптер, ctx)
            assert not _отказ_не_поддержано(исход), (
                f"возможность {возможность} заявлена, а отвечает «не поддерживается»"
            )
            continue
        try:
            исход = _проба(возможность, стенд_a, адаптер, ctx)
        except AdapterError as отказ:
            assert отказ.code == errors.NOT_SUPPORTED, (
                f"незаявленная возможность {возможность} отвечает кодом "
                f"{отказ.code}, а должна — {errors.NOT_SUPPORTED}"
            )
        else:
            assert _отказ_не_поддержано(исход), (
                f"незаявленная возможность {возможность} не отказала: {исход!r}"
            )


# ─────────────────────────── C03–C04: поиск ───────────────────────────


def test_c03_поиск_отдаёт_варианты_с_непустыми_и_разными_ссылками(стенд_a):
    адаптер = стенд_a.адаптер()
    ctx = стенд_a.контекст()
    варианты = адаптер.search_offers(стенд_a.kit.query, ctx)

    assert isinstance(варианты, list) and варианты
    assert all(isinstance(в, Offer) for в in варианты)
    assert all(в.offer_id for в in варианты), "пустая ссылка не даёт сослаться на вариант"
    ссылки = [в.offer_id for в in варианты]
    assert len(set(ссылки)) == len(ссылки), f"ссылки вариантов повторяются: {ссылки}"
    assert all(isinstance(в.availability_known, bool) for в in варианты), (
        "признак сведений о наличии обязан быть логическим: `None` здесь означал бы "
        "третье состояние, которого в контракте К-3 нет"
    )


def test_c04_поиск_без_результатов_даёт_пустой_список(стенд_a):
    адаптер = стенд_a.адаптер()
    варианты = адаптер.search_offers(стенд_a.kit.empty_query, стенд_a.контекст())
    assert варианты == [], (
        "пусто — законный ответ поиска. `None` или исключение разошлись бы по коду "
        "и всплыли далеко от причины"
    )


# ─────────────────────────── C05–C08: расчёт ───────────────────────────


def test_c05_расчёт_в_валюте_и_шкале_профиля(стенд_a):
    адаптер = стенд_a.адаптер()
    ctx = стенд_a.контекст()
    вариант = стенд_a.первый_вариант(адаптер, ctx)
    расчёт = адаптер.quote(вариант.offer_id, стенд_a.kit.quote_params(вариант), ctx)

    шкала = стенд_a.kit.profile["meta"]["money_scale"]
    assert isinstance(расчёт, Quote)
    суммы = [расчёт.total, *(с.total for с in расчёт.lines)]
    суммы += [с.unit_price for с in расчёт.lines]
    for сумма in суммы:
        assert isinstance(сумма, Money)
        assert isinstance(сумма.amount_minor, int) and not isinstance(
            сумма.amount_minor, bool
        ), "деньги — целое число минимальных единиц (АИ-8)"
        assert сумма.currency == ctx.currency, (
            f"расчёт в {сумма.currency}, а разговор в {ctx.currency}: "
            f"конвертации у адаптера нет"
        )
        assert сумма.scale == шкала, f"шкала {сумма.scale} вместо meta.money_scale {шкала}"


def test_c06_итог_равен_сумме_строк_а_строка_произведению(стенд_a):
    """Правило G1 сверяет и итог, и строки: расхождение ломает проверку ответа."""
    адаптер = стенд_a.адаптер()
    ctx = стенд_a.контекст()
    вариант = стенд_a.первый_вариант(адаптер, ctx)
    расчёт = адаптер.quote(вариант.offer_id, стенд_a.kit.quote_params(вариант), ctx)

    assert расчёт.lines, "разбивка пуста: правилу G1 нечем проверить отдельные позиции"
    for строка in расчёт.lines:
        assert isinstance(строка.qty, Decimal), (
            "количество — Decimal: произведение с ценой в плавающей точке даёт "
            "ту самую копеечную ошибку (АИ-8)"
        )
        ожидаемо = int(
            (строка.qty * Decimal(строка.unit_price.amount_minor)).quantize(
                Decimal(1), rounding=ROUND_HALF_UP
            )
        )
        assert строка.total.amount_minor == ожидаемо, (
            f"строка {строка.code!r}: {строка.qty} × "
            f"{строка.unit_price.amount_minor} = {ожидаемо}, "
            f"а в строке {строка.total.amount_minor}"
        )
    assert расчёт.total.amount_minor == sum(с.total.amount_minor for с in расчёт.lines)


def test_c07_расчёт_не_подтверждает_наличие(стенд_a):
    """АИ-13: расчёт отвечает «сколько стоит», а не «свободно ли»."""
    адаптер = стенд_a.адаптер()
    ctx = стенд_a.контекст()
    for запрос in (стенд_a.kit.query, стенд_a.kit.unknown_availability_query):
        вариант = стенд_a.первый_вариант(адаптер, ctx, запрос)
        расчёт = адаптер.quote(вариант.offer_id, стенд_a.kit.quote_params(вариант), ctx)
        assert расчёт.availability_confirmed is False


def test_c08_расчёт_несуществующего_варианта_отказывает_кодом(стенд_a):
    адаптер = стенд_a.адаптер()
    ctx = стенд_a.контекст()
    with pytest.raises(AdapterError) as отказ:
        адаптер.quote(стенд_a.kit.unknown_offer_id, {}, ctx)
    assert отказ.value.code == errors.OFFER_NOT_FOUND, (
        f"несуществующий вариант отвечает кодом {отказ.value.code}: вызывающему "
        f"нечем отличить «нет такого варианта» от сбоя"
    )


# ─────────────────────────── C09–C12: операция ───────────────────────────


def test_c09_операция_выполняется_и_возвращает_ссылку(стенд_a):
    адаптер = стенд_a.адаптер()
    ctx = стенд_a.контекст(key="c09-ключ")
    вариант = стенд_a.первый_вариант(адаптер, ctx)

    исход = адаптер.create_booking(стенд_a.kit.booking_params(вариант), ctx)

    assert исход.status is OperationStatusCode.OK, f"отказ {исход.error_code}"
    assert исход.operation_ref, "без ссылки нельзя будет спросить статус"
    assert исход.idempotency_key == ctx.idempotency_key
    assert исход.payload.get("booking_state") in errors.BOOKING_STATES

    # Ключи с общим началом обязаны давать разные ссылки. Ключи бывают
    # осмысленные (`evt:2026-12-13:…`) и упорядоченные по времени: отрежь от
    # такого первые знаки — и две разные операции получат одну ссылку.
    общее_начало = "0123456789abcdef"
    assert адаптер.operation_ref_for(f"{общее_начало}-первый") != адаптер.operation_ref_for(
        f"{общее_начало}-второй"
    ), "ссылка на операцию выведена из начала ключа, а не из всего ключа"


def test_c10_повтор_с_тем_же_ключом_не_создаёт_вторую_запись(стенд_a):
    """Повтор события — норма очереди, а не исключение (ТЗ 3.2.3)."""
    адаптер = стенд_a.адаптер()
    ctx = стенд_a.контекст(key="c10-ключ")
    вариант = стенд_a.первый_вариант(адаптер, ctx)
    параметры = стенд_a.kit.booking_params(вариант)

    первый = адаптер.create_booking(параметры, ctx)
    было = стенд_a.kit.count_operations()
    второй = адаптер.create_booking(параметры, ctx)

    assert первый.status is второй.status is OperationStatusCode.OK
    assert первый.operation_ref == второй.operation_ref
    assert стенд_a.kit.count_operations() == было, "повтор создал вторую запись"

    # Повтор с ДРУГИМИ параметрами обязан описывать ту запись, которая в
    # источнике есть, а не ту, о которой просят сейчас. Иначе факты хода
    # подтвердят наличие варианта, который никто не бронировал (АИ-13).
    другой = стенд_a.первый_вариант(
        адаптер, ctx, стенд_a.kit.unknown_availability_query
    )
    повтор = адаптер.create_booking(стенд_a.kit.booking_params(другой), ctx)
    assert повтор.status is OperationStatusCode.OK
    assert повтор.operation_ref == первый.operation_ref
    assert повтор.payload.get("offer_id") == первый.payload.get("offer_id"), (
        "повтор с другими параметрами описал не ту запись, что лежит в источнике"
    )
    assert стенд_a.kit.count_operations() == было


def test_c11_операция_без_ключа_идемпотентности_не_выполняется(стенд_a):
    адаптер = стенд_a.адаптер()
    ctx_без_ключа = стенд_a.контекст()
    вариант = стенд_a.первый_вариант(адаптер, ctx_без_ключа)
    было = стенд_a.kit.count_operations()

    исход = адаптер.create_booking(стенд_a.kit.booking_params(вариант), ctx_без_ключа)

    assert исход.status is OperationStatusCode.FAILED
    assert исход.error_code == errors.IDEMPOTENCY_KEY_REQUIRED
    assert стенд_a.kit.count_operations() == было, (
        "операция без ключа оставила запись: повтор события создал бы вторую (АИ-5)"
    )


def test_c12_негодные_параметры_отказывают_без_записи_и_без_исключения(стенд_a):
    адаптер = стенд_a.адаптер()
    ctx = стенд_a.контекст(key="c12-ключ")
    было = стенд_a.kit.count_operations()

    исход = адаптер.create_booking(стенд_a.kit.bad_params, ctx)

    assert исход.status is OperationStatusCode.FAILED
    assert исход.error_code, "отказ без кода нечем обработать вызывающему"
    assert исход.error_code != errors.INTERNAL_ERROR, (
        "негодные параметры привели к внутреннему сбою: адаптер не проверил вход, "
        "а упал на нём"
    )
    assert стенд_a.kit.count_operations() == было


# ─────────────────────── C13–C15: сбои источника ───────────────────────


def test_c13_недоступный_источник_не_выпускает_исключения(стенд_a):
    """Сбой источника не обрушивает ход: клиент получает ответ, а не молчание."""
    рабочий = стенд_a.адаптер()
    ctx = стенд_a.контекст(key="c13-ключ")
    вариант = стенд_a.первый_вариант(рабочий, ctx)

    сломанный = стенд_a.адаптер(MODE_UNAVAILABLE)
    было = стенд_a.kit.count_operations()

    with pytest.raises(AdapterError) as отказ_поиска:
        сломанный.search_offers(стенд_a.kit.query, ctx)
    assert отказ_поиска.value.code == errors.SOURCE_UNAVAILABLE

    with pytest.raises(AdapterError) as отказ_расчёта:
        сломанный.quote(вариант.offer_id, стенд_a.kit.quote_params(вариант), ctx)
    assert отказ_расчёта.value.code == errors.SOURCE_UNAVAILABLE

    исход = сломанный.create_booking(стенд_a.kit.booking_params(вариант), ctx)
    assert исход.status in (OperationStatusCode.FAILED, OperationStatusCode.UNKNOWN)
    assert исход.error_code != errors.INTERNAL_ERROR, (
        "недоступность источника пришла как внутренний сбой: по такому ответу "
        "нельзя решить, допустим ли повтор"
    )
    if исход.status is OperationStatusCode.FAILED:
        # Источник не ответил вовсе, значит операция НЕ выполнена, и повтор
        # допустим. Любой другой код здесь означал бы иное.
        assert исход.error_code == errors.SOURCE_UNAVAILABLE
    assert стенд_a.kit.count_operations() == было


def test_c14_потерянный_ответ_даёт_unknown_и_проверяется_статусом(стенд_a):
    """ТЗ 3.2.3: после `unknown` спрашивают статус, а не повторяют операцию.

    Два режима снаружи неразличимы — оба дают `UNKNOWN`, — и только вопрос о
    статусе показывает, что в одном случае запись у источника есть, а в другом
    нет. Повтор вместо вопроса создал бы вторую бронь на то же место.
    """
    рабочий = стенд_a.адаптер()
    ctx_выполнено = стенд_a.контекст(key="c14-выполнено")
    вариант = стенд_a.первый_вариант(рабочий, ctx_выполнено)
    параметры = стенд_a.kit.booking_params(вариант)

    потерян_после = стенд_a.адаптер(MODE_TIMEOUT_THEN_OK).create_booking(
        параметры, ctx_выполнено
    )
    assert потерян_после.status is OperationStatusCode.UNKNOWN
    assert потерян_после.operation_ref, (
        "ссылка на операцию обязана быть известна и при потерянном ответе: "
        "иначе статус не у чего спросить"
    )
    статус_после = рабочий.operation_status(потерян_после.operation_ref, ctx_выполнено)
    assert статус_после.status is OperationStatusCode.OK

    ctx_не_дошло = стенд_a.контекст(key="c14-не-дошло")
    потерян_до = стенд_a.адаптер(MODE_TIMEOUT_THEN_FAILED).create_booking(
        параметры, ctx_не_дошло
    )
    assert потерян_до.status is OperationStatusCode.UNKNOWN
    статус_до = рабочий.operation_status(потерян_до.operation_ref, ctx_не_дошло)
    assert статус_до.status is OperationStatusCode.FAILED
    assert статус_до.error_code == errors.OPERATION_NOT_FOUND

    # Источник не ответил и на сам вопрос о статусе. Это `UNKNOWN`, а не
    # `FAILED`: «не знаю» не значит «не выполнено», и отвечать отказом здесь
    # значит разрешить повтор операции, которая могла пройти.
    статус_молчит = стенд_a.адаптер(MODE_UNAVAILABLE).operation_status(
        потерян_после.operation_ref, ctx_выполнено
    )
    assert статус_молчит.status is OperationStatusCode.UNKNOWN


def test_c15_статус_неизвестной_ссылки_отказывает_кодом(стенд_a):
    адаптер = стенд_a.адаптер()
    ctx = стенд_a.контекст()
    исход = адаптер.operation_status(адаптер.operation_ref_for("нет-такой-ключ"), ctx)
    assert исход.status is OperationStatusCode.FAILED
    assert исход.error_code == errors.OPERATION_NOT_FOUND


# ─────────────────────── C16–C19: факты для проверки ───────────────────────


def test_c16_ход_без_фактов_даёт_пустые_коллекции(стенд_a):
    """Отсутствие факта обязано дойти до проверки как отсутствие (АИ-7)."""
    факты = стенд_a.адаптер().facts_for_reply({})

    assert факты.sums == [] and факты.currencies == []
    assert факты.conditions == [] and факты.source_refs == []
    assert факты.statuses == {} and факты.availability == {}
    assert факты.services == []


def test_c17_после_расчёта_в_фактах_суммы_но_не_наличие(стенд_a):
    адаптер = стенд_a.адаптер()
    ctx = стенд_a.контекст()
    вариант = стенд_a.первый_вариант(адаптер, ctx)
    расчёт = адаптер.quote(вариант.offer_id, стенд_a.kit.quote_params(вариант), ctx)

    факты = адаптер.facts_for_reply(
        {"profile_version_id": ctx.profile_version_id, "quotes": [расчёт]}
    )

    assert расчёт.total in факты.sums
    for строка in расчёт.lines:
        assert строка.total.amount_minor == 0 or строка.total in факты.sums
    assert факты.currencies == [ctx.currency]
    assert факты.availability.get(вариант.offer_id, "нет ключа") in (None, False), (
        "расчёт подтвердил наличие: сказать «забронировано» можно только после "
        "успешной операции (АИ-13)"
    )
    assert факты.services, "ассортимент известен из профиля всегда (G2)"


def test_c18_подтверждение_наличия_только_после_успешной_операции(стенд_a):
    адаптер = стенд_a.адаптер()
    kit = стенд_a.kit

    ctx_да = стенд_a.контекст(key="c18-подтверждено")
    вариант_да = стенд_a.первый_вариант(адаптер, ctx_да, kit.query)
    исход_да = адаптер.create_booking(kit.booking_params(вариант_да), ctx_да)
    assert исход_да.status is OperationStatusCode.OK
    assert исход_да.payload.get("booking_state") == errors.STATE_CONFIRMED, (
        "контроль не пройден: набор обещал подтверждаемый вариант по основному "
        "запросу, а источник ответил иначе"
    )

    факты_да = адаптер.facts_for_reply(
        {"profile_version_id": ctx_да.profile_version_id, "operations": [исход_да]}
    )
    assert факты_да.statuses[исход_да.operation_ref] == "ok"
    assert факты_да.availability[вариант_да.offer_id] is True

    ctx_нет = стенд_a.контекст(key="c18-сотрудник")
    вариант_нет = стенд_a.первый_вариант(
        адаптер, ctx_нет, kit.unknown_availability_query
    )
    исход_нет = адаптер.create_booking(kit.booking_params(вариант_нет), ctx_нет)
    assert исход_нет.status is OperationStatusCode.OK
    assert исход_нет.payload.get("booking_state") == errors.STATE_PENDING_STAFF

    факты_нет = адаптер.facts_for_reply(
        {"profile_version_id": ctx_нет.profile_version_id, "operations": [исход_нет]}
    )
    assert факты_нет.statuses[исход_нет.operation_ref] == errors.STATE_PENDING_STAFF
    assert факты_нет.availability.get(вариант_нет.offer_id) is not True, (
        "«заявка записана, подтверждает сотрудник» — не подтверждение наличия"
    )


def test_c19_без_сведений_о_наличии_факт_остаётся_неизвестным(стенд_a):
    """R3.11: подстановка значения по умолчанию вместо «не знаю» ловится здесь."""
    адаптер = стенд_a.адаптер()
    ctx = стенд_a.контекст()
    варианты = адаптер.search_offers(стенд_a.kit.unknown_availability_query, ctx)
    assert варианты, "контроль не пройден: набор обещал вариант без сведений о наличии"

    for вариант in варианты:
        assert вариант.availability_known is False

    факты = адаптер.facts_for_reply(
        {"profile_version_id": ctx.profile_version_id, "offers": варианты}
    )
    for вариант in варианты:
        assert факты.availability[вариант.offer_id] is None, (
            "«источник не знает» обязано доходить как None: False означало бы "
            "«мест нет», а это ответ источника, которого он не давал"
        )


# ─────────────────────── C20–C23: изоляция, время, чистота ───────────────────────


def test_c20_данные_одной_организации_невидимы_другой(стенд):
    """АИ-10: адаптер работает от имени организации из контекста, и только её."""
    kit = стенд.kit
    with organization_scope(стенд.организация_a):
        адаптер = стенд.адаптер()
        ctx_a = стенд.контекст(key="c20-ключ")
        вариант = стенд.первый_вариант(адаптер, ctx_a)
        исход = адаптер.create_booking(kit.booking_params(вариант), ctx_a)
        assert исход.status is OperationStatusCode.OK
        записей_у_a = kit.count_operations()

    with organization_scope(стенд.организация_b):
        чужой = стенд.адаптер()
        ctx_b = стенд.контекст(своя=False)
        assert чужой.search_offers(kit.query, ctx_b) == [], (
            "вторая организация видит варианты первой: источник адаптера не "
            "разделён по организациям"
        )
        статус = чужой.operation_status(исход.operation_ref, ctx_b)
        assert статус.status is OperationStatusCode.FAILED
        assert статус.error_code == errors.OPERATION_NOT_FOUND
        assert kit.count_operations() == 0

    with organization_scope(стенд.организация_a):
        assert kit.count_operations() == записей_у_a, (
            "записи первой организации изменились при работе от имени второй"
        )

    # Вне контекста организации вовсе: адаптер обязан входить в него сам, по
    # организации из `AdapterContext`. Иначе он работает только там, где
    # контекст уже установил кто-то другой, — а в очереди задач это не так.
    варианты_без_контекста = стенд.адаптер().search_offers(kit.query, ctx_a)
    assert варианты_без_контекста, (
        "без установленного контекста организации адаптер не нашёл ничего: "
        "организацию он обязан брать из контекста хода, а не из окружения"
    )

    # Контекст одной организации, а ход — от имени другой. Это не «пусто» и не
    # отказ с кодом, а остановка: расхождение означает ошибку в коде, и тихо
    # отдать по нему хоть что-нибудь нельзя.
    with organization_scope(стенд.организация_b):
        with pytest.raises(TenantIsolationViolation):
            стенд.адаптер().search_offers(kit.query, ctx_a)


def test_c21_время_отдаётся_со_смещением_пояса_профиля(стенд_a):
    адаптер = стенд_a.адаптер()
    ctx = стенд_a.контекст(key="c21-ключ")
    смещение = стенд_a.kit.timezone_offset

    варианты = адаптер.search_offers(стенд_a.kit.query, ctx)
    _моменты_со_смещением(варианты, "вариантах", смещение)

    вариант = варианты[0]
    расчёт = адаптер.quote(вариант.offer_id, стенд_a.kit.quote_params(вариант), ctx)
    _моменты_со_смещением(расчёт, "расчёте", смещение)

    исход = адаптер.create_booking(стенд_a.kit.booking_params(вариант), ctx)
    _моменты_со_смещением(исход, "результате операции", смещение)


def test_c22_в_графе_dto_нет_чисел_с_плавающей_точкой(стенд_a):
    адаптер = стенд_a.адаптер()
    ctx = стенд_a.контекст(key="c22-ключ")

    варианты = адаптер.search_offers(стенд_a.kit.query, ctx)
    _без_float(варианты, "вариантах")

    вариант = варианты[0]
    расчёт = адаптер.quote(вариант.offer_id, стенд_a.kit.quote_params(вариант), ctx)
    _без_float(расчёт, "расчёте")

    исход = адаптер.create_booking(стенд_a.kit.booking_params(вариант), ctx)
    _без_float(исход, "результате операции")

    _без_float(
        адаптер.facts_for_reply(
            {
                "profile_version_id": ctx.profile_version_id,
                "offers": варианты,
                "quotes": [расчёт],
                "operations": [исход],
            }
        ),
        "фактах хода",
    )


def test_c23_вызов_не_меняет_переданное_и_расчёт_повторяем(стенд_a):
    """Чистота входа: адаптер, правящий переданный словарь, ломает вызывающего.

    Повторяемость расчёта — не про кеш: она означает, что цена выведена из
    данных источника, а не из текущего мгновения. Расчёт, зависящий от часов,
    нельзя ни проверить правилом G1, ни воспроизвести в протоколе испытаний.
    """
    адаптер = стенд_a.адаптер()
    ctx = стенд_a.контекст(key="c23-ключ")

    запрос = deepcopy(стенд_a.kit.query)
    снимок_запроса = deepcopy(запрос)
    варианты = адаптер.search_offers(запрос, ctx)
    assert запрос == снимок_запроса, "поиск изменил переданный запрос"

    вариант = варианты[0]
    параметры = deepcopy(стенд_a.kit.quote_params(вариант))
    снимок_параметров = deepcopy(параметры)
    первый = адаптер.quote(вариант.offer_id, параметры, ctx)
    assert параметры == снимок_параметров, "расчёт изменил переданные параметры"

    второй = адаптер.quote(вариант.offer_id, параметры, ctx)
    assert первый == второй, "два одинаковых расчёта дали разный результат"

    параметры_операции = deepcopy(стенд_a.kit.booking_params(вариант))
    снимок_операции = deepcopy(параметры_операции)
    адаптер.create_booking(параметры_операции, ctx)
    assert параметры_операции == снимок_операции, "операция изменила переданные параметры"
