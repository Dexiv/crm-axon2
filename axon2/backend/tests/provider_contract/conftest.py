"""Стенд контрактного набора поставщиков: один набор на любую реализацию.

Параметризуется реестром, а не списком имён: добавление поставщика — локальной
модели или второго внешнего API — не должно требовать правки общего теста
(ТЗ 3.2.2, ADR-0003).

Базы данных этому набору не нужно вовсе: поставщик ничего не хранит. Это не
экономия, а свойство порта — оно же делает проверку быстрой настолько, что её
можно гонять на каждом сохранении файла.
"""

from __future__ import annotations

import importlib

import pytest

from axon.providers.registry import registry
from axon.providers.testkit import ProviderKit


def pytest_generate_tests(metafunc) -> None:
    """Размножить проверки по именам поставщиков из реестра.

    Хук, а не параметр фикстуры: он выполняется во время сбора тестов, то есть
    заведомо после запуска Django, когда приложение поставщиков уже
    зарегистрировалось. Параметр, вычисленный при импорте, увидел бы пустой
    реестр и дал бы ноль проверок — зелёный прогон, не проверивший ничего.
    """
    if "поставщик" in metafunc.fixturenames:
        имена = registry.available()
        metafunc.parametrize("поставщик", имена, ids=list(имена))


@pytest.fixture
def kit(поставщик: str) -> ProviderKit:
    пакет = type(registry.create(поставщик)).__module__.rsplit(".", 1)[0]
    модуль = importlib.import_module(f"{пакет}.testkit")
    набор = модуль.build()
    assert isinstance(набор, ProviderKit), (
        f"{пакет}.testkit.build() вернул {type(набор).__name__}, а не ProviderKit"
    )
    return набор
