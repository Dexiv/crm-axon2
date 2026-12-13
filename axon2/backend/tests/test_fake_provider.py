"""Заглушка поставщика: детерминированность и сценарность (задача R4-60-03).

Контрактный набор проверяет, что заглушка держит обещания порта. Здесь — то, ради
чего она вообще написана: один сценарий даёт один и тот же ответ, а задержки,
отказы и вызовы инструментов задаются фикстурой, а не ловятся у живого API.
"""

from __future__ import annotations

from decimal import Decimal

import pytest

from axon.providers import errors
from axon.providers.fake.provider import ПРИСТАВКА, FakePlan, FakeProvider, FakeStep
from axon.providers.fake.testkit import запрос
from axon.core.ports.llm_provider import (
    ChatMessage,
    CostSource,
    GenerationParams,
    LlmRequest,
    Role,
    Usage,
)

ПРОГОНОВ = 10


def заглушка(plan: FakePlan | None = None) -> FakeProvider:
    """Заглушка, не занимающая время ожиданием."""
    return FakeProvider(plan, sleep=lambda _: None)


def test_один_запрос_даёт_побайтово_один_ответ():
    """Критерий задачи: 10 прогонов из 10 дают один ответ.

    Это не придирка к стабильности. На заглушке проверяются таймауты, гонки и
    исчерпание попыток: плавающий ответ превратил бы красный тест в «так
    совпало», а это худший вид теста — ему перестают верить.
    """
    ответы = {заглушка().generate(запрос()).text for _ in range(ПРОГОНОВ)}
    assert len(ответы) == 1
    assert next(iter(ответы)).startswith(ПРИСТАВКА), (
        "по ответу заглушки должно быть сразу видно, что он не от модели: "
        "прогон с такими ответами в зачётные не годится"
    )


def test_разные_запросы_дают_разные_ответы():
    другой = LlmRequest(
        system="Ты помощник организации. Отвечай только по фактам хода.",
        messages=[ChatMessage(role=Role.USER, content="А на завтра?")],
        params=GenerationParams(temperature=Decimal("0.2"), seed=42),
    )
    assert заглушка().generate(запрос()).text != заглушка().generate(другой).text


def test_зерно_генерации_меняет_ответ():
    """Поставщик, поддерживающий зерно, на разных зёрнах отвечает по-разному.

    Заглушка обязана вести себя так же: иначе на ней нельзя проверить, что зерно
    вообще доходит до поставщика, а без зерна прогон невоспроизводим (ТЗ 6.1).
    """
    основа = запрос()
    с_другим_зерном = LlmRequest(
        system=основа.system,
        messages=основа.messages,
        params=GenerationParams(temperature=Decimal("0.2"), seed=7),
    )
    assert заглушка().generate(основа).text != заглушка().generate(с_другим_зерном).text


def test_шаги_плана_расходуются_по_вызовам():
    """Ход с двумя исправлениями — это три вызова модели подряд (К-6)."""
    поставщик = заглушка(
        FakePlan(
            steps=(
                FakeStep(text="первый"),
                FakeStep(text="второй"),
                FakeStep(text="третий"),
            )
        )
    )
    assert [поставщик.generate(запрос()).text for _ in range(3)] == [
        "первый",
        "второй",
        "третий",
    ]


def test_последний_шаг_повторяется():
    """Шагов может быть меньше, чем вызовов: считать их заранее не требуется."""
    поставщик = заглушка(FakePlan(steps=(FakeStep(text="один"),)))
    assert [поставщик.generate(запрос()).text for _ in range(3)] == ["один"] * 3


def test_задержка_больше_бюджета_даёт_таймаут_не_тратя_времени():
    """Проверке семидесятисекундной задержки незачем занимать семьдесят секунд."""
    поставщик = заглушка(FakePlan(steps=(FakeStep(delay_s=70.0),)))
    запрос_с_бюджетом = LlmRequest(system="s", timeout_s=5.0)

    ответ = поставщик.generate(запрос_с_бюджетом)

    assert ответ.timed_out is True
    assert ответ.error_code == errors.MODEL_TIMEOUT
    # Ждала заглушка ровно бюджет, а не всю задержку: так ведёт себя и
    # настоящий поставщик при истечении срока чтения.
    assert поставщик.slept_s == pytest.approx(5.0)


def test_задержка_в_пределах_бюджета_ответ_не_ломает():
    поставщик = заглушка(FakePlan(steps=(FakeStep(text="успела", delay_s=1.0),)))
    ответ = поставщик.generate(LlmRequest(system="s", timeout_s=5.0))
    assert ответ.text == "успела" and ответ.timed_out is False
    assert ответ.latency_ms == 1000


def test_заглушка_не_придумывает_расход():
    """У заглушки нет стоимости, и выдумывать правдоподобные копейки нельзя:
    они попали бы в смету на 180 прогонов и сделали бы её ложной (АИ-11)."""
    assert заглушка().generate(запрос()).usage is None


def test_расход_можно_задать_планом():
    """Журнал телеметрии надо чем-то проверять, и это «чем-то» — план."""
    расход = Usage(
        prompt_tokens=100,
        completion_tokens=20,
        cost_amount_minor=15,
        cost_currency="KGS",
        cost_source=CostSource.TARIFF_CALC,
    )
    ответ = заглушка(FakePlan(steps=(FakeStep(text="т", usage=расход),))).generate(
        запрос()
    )
    assert ответ.usage == расход


def test_стоимость_без_источника_собрать_нельзя():
    """Проверка стоит в самом DTO: соблазн подставить ноль возникает в каждой
    реализации по отдельности, а запрет должен быть один (АИ-11)."""
    with pytest.raises(ValueError):
        Usage(cost_amount_minor=0, cost_currency="KGS", cost_source=CostSource.UNKNOWN)
    with pytest.raises(ValueError):
        Usage(cost_source=CostSource.MEASURED)
