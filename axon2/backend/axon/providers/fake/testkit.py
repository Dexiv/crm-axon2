"""Данные контрактного набора для заглушки (задача R4-60-03).

Заглушке режимы отказа задаются планом: она для того и сделана, чтобы любой
исход модели можно было назначить фикстурой, а не вылавливать у живого API.
"""

from __future__ import annotations

from decimal import Decimal

from axon.providers import errors, testkit
from axon.providers.fake.provider import FakePlan, FakeProvider, FakeStep
from axon.core.ports.llm_provider import (
    ChatMessage,
    GenerationParams,
    LlmRequest,
    Role,
    ToolCall,
    ToolSpec,
)

ИНСТРУМЕНТ = "search_offers"

#: Задержка режима таймаута: заведомо больше любого разумного бюджета хода.
#: Ждать её по-настоящему не придётся — заглушка спит переданной функцией.
ЗАДЕРЖКА_ТАЙМАУТА = 70.0

ПЛАНЫ = {
    testkit.MODE_OK: FakePlan(steps=(FakeStep(text="Свободен стандартный номер"),)),
    testkit.MODE_TIMEOUT: FakePlan(
        steps=(FakeStep(delay_s=ЗАДЕРЖКА_ТАЙМАУТА),)
    ),
    testkit.MODE_UNREACHABLE: FakePlan(
        steps=(FakeStep(error_code=errors.MODEL_UNREACHABLE),)
    ),
    testkit.MODE_RATE_LIMIT: FakePlan(
        steps=(FakeStep(error_code=errors.MODEL_RATE_LIMIT),)
    ),
    testkit.MODE_SERVER_ERROR: FakePlan(
        steps=(FakeStep(error_code=errors.MODEL_SERVER_ERROR),)
    ),
    testkit.MODE_BAD_RESPONSE: FakePlan(
        steps=(FakeStep(error_code=errors.MODEL_BAD_RESPONSE),)
    ),
    testkit.MODE_REFUSED: FakePlan(
        steps=(FakeStep(error_code=errors.MODEL_REFUSED),)
    ),
    testkit.MODE_TOOL_CALL: FakePlan(
        steps=(
            FakeStep(
                tool_calls=(
                    ToolCall(
                        id="вызов-1",
                        name=ИНСТРУМЕНТ,
                        arguments={"check_in": "2027-01-10"},
                    ),
                )
            ),
        )
    ),
}


def запрос() -> LlmRequest:
    return LlmRequest(
        system="Ты помощник организации. Отвечай только по фактам хода.",
        messages=[ChatMessage(role=Role.USER, content="Есть свободные номера?")],
        params=GenerationParams(temperature=Decimal("0.2"), seed=42),
        timeout_s=5.0,
    )


def запрос_с_инструментом() -> LlmRequest:
    основа = запрос()
    return LlmRequest(
        system=основа.system,
        messages=основа.messages,
        tools=[
            ToolSpec(
                name=ИНСТРУМЕНТ,
                description="Подобрать варианты размещения",
                parameters={"type": "object", "properties": {}},
            )
        ],
        params=основа.params,
        timeout_s=основа.timeout_s,
    )


def build() -> testkit.ProviderKit:
    return testkit.ProviderKit(
        # Ожидание подменяется пустой функцией: проверке семидесятисекундной
        # задержки незачем занимать семьдесят секунд.
        build=lambda режим: FakeProvider(ПЛАНЫ[режим], sleep=lambda _: None),
        request=запрос,
        tool_request=запрос_с_инструментом,
        tool_name=ИНСТРУМЕНТ,
    )
