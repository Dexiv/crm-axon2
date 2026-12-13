"""Реестр адаптеров и типы контракта К-3 (задача R3-60-10)."""

from __future__ import annotations

from decimal import Decimal

import pytest

from axon.adapters.registry import AdapterRegistry, AdapterUnavailable, DuplicateAdapter
from axon.core.ports.domain_adapter import (
    AdapterContext,
    Capability,
    FactSet,
    Money,
    OperationResult,
    OperationStatusCode,
    Quote,
)


class Простой:
    name = "demo"
    version = "1.0"

    def capabilities(self):
        return {Capability.SEARCH_OFFERS, Capability.QUOTE}


class Другой(Простой):
    name = "demo"
    version = "2.0"


def test_регистрация_и_поиск():
    реестр = AdapterRegistry()
    реестр.register(Простой)
    assert реестр.is_available("demo", "1.0")
    assert not реестр.is_available("demo", "9.9")
    assert реестр.available() == [("demo", "1.0")]


def test_дубль_пары_имя_версия_отвергается():
    """Два адаптера под одним именем — неизвестно, какой исполнит операцию."""
    реестр = AdapterRegistry()
    реестр.register(Простой)

    class Подмена(Простой):
        pass

    with pytest.raises(DuplicateAdapter):
        реестр.register(Подмена)


def test_повторная_регистрация_того_же_класса_безвредна():
    """Приложение может инициализироваться дважды — это не ошибка."""
    реестр = AdapterRegistry()
    реестр.register(Простой)
    реестр.register(Простой)
    assert len(реестр) == 1


def test_разные_версии_живут_рядом():
    """Старая версия нужна, пока на ней есть живые диалоги (АИ-6)."""
    реестр = AdapterRegistry()
    реестр.register(Простой)
    реестр.register(Другой)
    assert реестр.available() == [("demo", "1.0"), ("demo", "2.0")]


def test_неизвестный_адаптер_даёт_отказ_а_не_пустоту():
    реестр = AdapterRegistry()
    with pytest.raises(AdapterUnavailable) as отказ:
        реестр.create("нет", "1.0")
    assert отказ.value.code == "E_ADAPTER_UNAVAILABLE"


def test_возможности_неизвестного_адаптера_пусты():
    """Вопрос «что он умеет» для несуществующего бессмыслен, но отказом на него
    отвечать нельзя: иначе каждый вызывающий сначала спрашивал бы о наличии."""
    assert AdapterRegistry().capabilities("нет", "1.0") == frozenset()


def test_адаптер_без_имени_не_регистрируется():
    реестр = AdapterRegistry()

    class БезИмени:
        pass

    with pytest.raises(ValueError):
        реестр.register(БезИмени)


# ─────────────────────────── типы контракта ───────────────────────────


def test_деньги_не_принимают_плавающую_точку():
    """АИ-8: на длинном счёте ошибка двоичной дроби превращается в реальные деньги."""
    with pytest.raises(TypeError):
        Money(amount_minor=10.5, currency="KGS")


def test_расчёт_не_подтверждает_наличие():
    """АИ-13: сказать «забронировано» можно только после успешной операции."""
    расчёт = Quote(
        offer_id="std_room",
        total=Money(250000, "KGS"),
        lines=[],
    )
    assert расчёт.availability_confirmed is False


def test_неизвестный_статус_не_равен_отказу():
    """ТЗ 3.2.3: после `unknown` надо спросить статус, а не повторять операцию.

    Слияние этих двух случаев приводит к двойным бронированиям.
    """
    неизвестно = OperationResult(
        status=OperationStatusCode.UNKNOWN, operation_ref=None, idempotency_key="k"
    )
    отказ = OperationResult(
        status=OperationStatusCode.FAILED, operation_ref=None, idempotency_key="k"
    )
    assert not неизвестно.succeeded and not отказ.succeeded
    assert неизвестно.status is not отказ.status


def test_пустые_факты_отличаются_от_неизвестности():
    """К-6: «сумм не было» и «источник не знает» — разные вердикты (АИ-7)."""
    факты = FactSet(sums=[], availability={"std_room": None})
    assert факты.sums == []
    assert факты.availability["std_room"] is None
    assert "std_room" in факты.availability


def test_контекст_не_несёт_доступа_к_crm():
    """Адаптер не обращается к моделям CRM: всё нужное приходит контекстом."""
    ctx = AdapterContext(
        organization_id="o",
        profile_version_id="v",
        locale="ru-RU",
        timezone="Asia/Bishkek",
        currency="KGS",
        request_id="r",
    )
    поля = set(ctx.__dataclass_fields__)
    assert поля == {
        "organization_id",
        "profile_version_id",
        "locale",
        "timezone",
        "currency",
        "request_id",
        "idempotency_key",
    }
