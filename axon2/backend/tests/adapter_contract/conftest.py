"""Стенд контрактного набора: один набор проверок на любую реализацию (К-3).

Набор параметризуется **реестром**, а не списком имён. Это не придирка к
оформлению: список имён в тесте пришлось бы править при добавлении адаптера, а
значит тест перестал бы доказывать то, ради чего написан — что новый вид бизнеса
подключается без правки общего кода (критерий 60.6, задача R3-100-03).

Откуда набор данных. Из реестра берётся класс реализации, из его модуля —
пакет адаптера, из пакета — модуль `testkit` с функцией `build()`. Ни одного
имени предметной области в самом наборе нет и быть не должно.

Стенд ставит ДВЕ организации, и обе с опубликованным профилем. Вторая нужна
единственной проверке — изоляции (C20), — но ставится всегда: профиль второй
организации публикуется тем же путём, и если бы публикация работала лишь в
первой, об этом стоило бы узнать здесь, а не на защите.

Публикация идёт настоящим путём `profiles.services.publish` с настоящим реестром.
Это попутно и есть доказательство, что класс запрета P5 проходит: пока ни один
адаптер не был зарегистрирован, опубликовать профиль было нельзя в принципе.
"""

from __future__ import annotations

import importlib
import uuid
from dataclasses import dataclass

import pytest

from axon.adapters.common.testkit import MODE_OK, TestKit
from axon.adapters.registry import registry
from axon.core.ports.domain_adapter import AdapterContext, BaseDomainAdapter, Offer
from axon.core.tenancy import organization_scope
from axon.profiles.services import publish


def pytest_generate_tests(metafunc) -> None:
    """Размножить проверки по парам «имя и версия» из реестра.

    Хук, а не параметр фикстуры: он выполняется во время сбора тестов, то есть
    заведомо после запуска Django, когда приложения адаптеров уже
    зарегистрировались. Параметр, вычисленный при импорте, мог бы увидеть пустой
    реестр и дать ноль проверок — то есть зелёный прогон, не проверивший ничего.
    """
    if "реализация" in metafunc.fixturenames:
        пары = sorted(registry.available())
        metafunc.parametrize(
            "реализация", пары, ids=[f"{имя}@{версия}" for имя, версия in пары]
        )


@pytest.fixture
def kit(реализация) -> TestKit:
    имя, версия = реализация
    пакет = type(registry.create(имя, версия)).__module__.rsplit(".", 1)[0]
    модуль = importlib.import_module(f"{пакет}.testkit")
    набор = модуль.build()
    assert isinstance(набор, TestKit), (
        f"{пакет}.testkit.build() вернул {type(набор).__name__}, а не TestKit: "
        f"контрактному набору нечем проверять эту реализацию"
    )
    return набор


@dataclass
class Стенд:
    """Две организации с опубликованным профилем; источник наполнен в первой."""

    kit: TestKit
    реализация: tuple[str, str]
    организация_a: str
    организация_b: str
    версия_a: str
    версия_b: str

    def адаптер(self, mode: str = MODE_OK) -> BaseDomainAdapter:
        return self.kit.build(mode)

    def контекст(
        self,
        *,
        своя: bool = True,
        key: str | None = None,
    ) -> AdapterContext:
        """Контекст хода. `своя=False` — контекст второй организации (C20)."""
        мета = self.kit.profile["meta"]
        return AdapterContext(
            organization_id=self.организация_a if своя else self.организация_b,
            profile_version_id=self.версия_a if своя else self.версия_b,
            locale=мета["locale"],
            timezone=мета["timezone"],
            currency=мета["currency"],
            request_id=str(uuid.uuid4()),
            idempotency_key=key,
        )

    def первый_вариант(self, адаптер, ctx, запрос: dict | None = None) -> Offer:
        варианты = адаптер.search_offers(запрос or self.kit.query, ctx)
        assert варианты, (
            "контроль не пройден: набор адаптера обещал варианты по этому запросу, "
            "а поиск вернул пусто — проверять нечего"
        )
        return варианты[0]


@pytest.fixture
def стенд(world, kit, реализация) -> Стенд:
    with organization_scope(str(world.a.org.id)):
        версия_a = publish(kit.profile, catalog=registry)
        kit.seed()
    with organization_scope(str(world.b.org.id)):
        версия_b = publish(kit.profile, catalog=registry)
    return Стенд(
        kit=kit,
        реализация=реализация,
        организация_a=str(world.a.org.id),
        организация_b=str(world.b.org.id),
        версия_a=str(версия_a.id),
        версия_b=str(версия_b.id),
    )


@pytest.fixture
def стенд_a(стенд) -> Стенд:
    """Тот же стенд, но внутри контекста первой организации.

    Отдельной фикстурой, потому что проверка изоляции обязана войти в контекст
    второй организации сама: вход в чужую организацию изнутри уже установленного
    контекста запрещён, и это правильно — иначе «изоляция» проверялась бы в
    условиях, которых в работающей системе не бывает.
    """
    with organization_scope(стенд.организация_a):
        yield стенд
