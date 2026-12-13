"""Контрактный набор поставщика модели: P01–P08 (ADR-0003, задача R4-60-01).

Проверяет заменяемость поставщика — требование ТЗ 3.2.2. Набор один, реализаций
две: внешний API и заглушка. Третья — локальная модель или второй внешний API —
проходит его же, и это единственное, чего от неё требуется.

Отдельно об одной проверке. P06 следит, чтобы поставщик **не придумывал расход**.
Это не мелочь учёта: смета на 180 зачётных прогонов считается по журналу, и
правдоподобный ноль в нём превращает смету в выдумку (АИ-11, ТЗ 6.3.2).
"""

from __future__ import annotations

import pytest

from axon.providers import errors, testkit
from axon.providers.registry import ProviderUnavailable, registry
from axon.core.ports.llm_provider import (
    CostSource,
    GenerationParams,
    LlmProvider,
    LlmResponse,
    ToolCall,
    params_hash,
)
from decimal import Decimal

#: Сколько реализаций обязано быть к гейту 60 %: внешний поставщик и заглушка
#: (ADR-0003). Третья — доказательство заменяемости — к гейту 90 %.
ПОСТАВЩИКОВ_К_ГЕЙТУ_60 = 2

#: Какой код отказа обязан вернуть каждый режим. Таблица общая: совпадение кодов
#: у разных реализаций и есть то, ради чего набор написан — иначе ход пришлось бы
#: разбирать для каждого поставщика по-своему.
КОДЫ_РЕЖИМОВ = {
    testkit.MODE_TIMEOUT: errors.MODEL_TIMEOUT,
    testkit.MODE_UNREACHABLE: errors.MODEL_UNREACHABLE,
    testkit.MODE_RATE_LIMIT: errors.MODEL_RATE_LIMIT,
    testkit.MODE_SERVER_ERROR: errors.MODEL_SERVER_ERROR,
    testkit.MODE_BAD_RESPONSE: errors.MODEL_BAD_RESPONSE,
    testkit.MODE_REFUSED: errors.MODEL_REFUSED,
}


def test_p00_в_реестре_есть_обе_реализации():
    """Пустой реестр дал бы ноль проверок, то есть зелёный прогон ни о чём."""
    имена = registry.available()
    assert len(имена) >= ПОСТАВЩИКОВ_К_ГЕЙТУ_60, (
        f"В реестре поставщиков {len(имена)}: {имена}. ADR-0003 требует внешнего "
        f"поставщика и заглушки"
    )


def test_p01_имя_модель_и_фабрика(поставщик, kit):
    экземпляр = registry.create(поставщик)
    assert isinstance(экземпляр, LlmProvider)
    assert экземпляр.name == поставщик
    assert экземпляр.model, (
        "имя модели пусто: по журналу нельзя будет сказать, чем получен ответ "
        "(ТЗ 6.1)"
    )
    with pytest.raises(ProviderUnavailable) as отказ:
        registry.create(f"{поставщик}-которого-нет")
    assert отказ.value.code == "E_MODEL_UNAVAILABLE"


def test_p02_обычный_запрос_даёт_ответ(kit):
    ответ = kit.build(testkit.MODE_OK).generate(kit.request())

    assert isinstance(ответ, LlmResponse)
    assert ответ.error_code is None, f"отказ {ответ.error_code} на обычном запросе"
    assert ответ.text, "ответ без текста и без вызова инструмента нечем обработать"
    assert ответ.timed_out is False
    assert ответ.latency_ms >= 0


def test_p03_один_запрос_даёт_один_ответ(kit):
    """Воспроизводимость: без неё прогон нельзя ни повторить, ни сравнить."""
    первый = kit.build(testkit.MODE_OK).generate(kit.request())
    второй = kit.build(testkit.MODE_OK).generate(kit.request())
    assert первый.text == второй.text
    assert [в.name for в in первый.tool_calls] == [в.name for в in второй.tool_calls]


@pytest.mark.parametrize("режим", sorted(КОДЫ_РЕЖИМОВ))
def test_p04_каждый_вид_отказа_даёт_свой_код(kit, режим):
    """Шесть видов отказа — шесть кодов, и ни одного исключения наружу.

    Сбой поставщика не обязан обрушивать ход: по К-4 п. 4 он ведёт к передаче
    диалога сотруднику, а CRM продолжает работать (АИ-14). Исключение вместо
    кода оставило бы клиента в молчании.
    """
    ответ = kit.build(режим).generate(kit.request())
    assert ответ.error_code == КОДЫ_РЕЖИМОВ[режим]
    assert ответ.text is None


def test_p05_истёкший_срок_помечен_отдельно(kit):
    """`timed_out` отличает «не успела» от «не ответила» (К-4 п. 2).

    Разница существенна: при таймауте запрос мог дойти до модели, и модель могла
    начать вызывать инструменты. Повторять такой вызов вслепую нельзя.
    """
    ответ = kit.build(testkit.MODE_TIMEOUT).generate(kit.request())
    assert ответ.timed_out is True
    assert ответ.error_code == errors.MODEL_TIMEOUT


def test_p06_поставщик_не_придумывает_расход(kit):
    """АИ-11: нулей вместо неизвестного в журнале быть не должно."""
    ответ = kit.build(testkit.MODE_OK).generate(kit.request())
    if ответ.usage is None:
        return  # «расход неизвестен» — законный и честный ответ
    расход = ответ.usage
    if расход.cost_source is CostSource.UNKNOWN:
        assert расход.cost_amount_minor is None, (
            "источник стоимости «неизвестно», а сумма указана: это и есть "
            "выдуманный расход"
        )
    else:
        assert расход.cost_amount_minor is not None and расход.cost_currency, (
            "источник стоимости назван, а суммы или валюты нет"
        )


def test_p07_вызов_инструмента_разбирается(kit):
    ответ = kit.build(testkit.MODE_TOOL_CALL).generate(kit.tool_request())

    assert ответ.error_code is None
    assert ответ.tool_calls, "вызов инструмента потерян при разборе ответа"
    вызов = ответ.tool_calls[0]
    assert isinstance(вызов, ToolCall)
    assert вызов.name == kit.tool_name
    assert вызов.id, "без идентификатора вызова ответ инструмента не с чем связать"
    assert isinstance(вызов.arguments, dict)


@pytest.mark.parametrize("режим", testkit.MODES)
def test_p08_ни_один_режим_не_выпускает_исключения(kit, режим):
    запрос = kit.tool_request() if режим == testkit.MODE_TOOL_CALL else kit.request()
    ответ = kit.build(режим).generate(запрос)
    assert isinstance(ответ, LlmResponse)


# ─────────────────── отпечаток условий генерации (К-9) ───────────────────


def test_отпечаток_параметров_устойчив_и_различает_условия():
    """Без отпечатка по журналу нельзя сказать, той ли моделью получен ответ."""
    базовые = GenerationParams(temperature=Decimal("0.2"), top_p=Decimal("0.95"))
    те_же = GenerationParams(temperature=Decimal("0.20"), top_p=Decimal("0.950"))
    другие = GenerationParams(temperature=Decimal("0.7"), top_p=Decimal("0.95"))

    assert params_hash(базовые, model="m") == params_hash(те_же, model="m"), (
        "0.2 и 0.20 — одно значение, и отпечаток обязан совпадать"
    )
    assert params_hash(базовые, model="m") != params_hash(другие, model="m")
    assert params_hash(базовые, model="m") != params_hash(базовые, model="другая"), (
        "та же температура на другой модели — другие условия прогона"
    )


def test_параметры_с_плавающей_точкой_отвергаются():
    """Двоичная дробь представляется по-разному: отпечаток разошёлся бы между
    машинами, и прогоны перестали бы сходиться (ТЗ 6.1)."""
    with pytest.raises(TypeError):
        GenerationParams(temperature=0.2)
