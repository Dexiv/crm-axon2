"""Данные контрактного набора для второго внешнего поставщика.

Набор тот же, что у первого: один контракт на все реализации (ТЗ 3.2.2). Тела
ответов записаны по формату chat completions — тому, который и отличает этого
поставщика от первого. Именно эти записанные тела и защищают от расхождения
разбора с форматом: изменится формат — изменятся они, и расхождение станет
видно.

Живого API здесь нет: проверка таймаута по настоящей сети стоила бы денег и не
воспроизводилась бы.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from axon.providers import testkit
from axon.providers.fake.testkit import запрос, запрос_с_инструментом
from axon.providers.http import TransportTimeout, TransportUnreachable
from axon.providers.openrouter.provider import OpenRouterProvider

ИНСТРУМЕНТ = "search_offers"

ОТВЕТ_ТЕКСТОМ = {
    "id": "gen-1",
    "choices": [
        {
            "finish_reason": "stop",
            "message": {"role": "assistant", "content": "Свободен стандартный номер"},
        }
    ],
    "usage": {"prompt_tokens": 120, "completion_tokens": 18},
}

ОТВЕТ_ВЫЗОВОМ = {
    "id": "gen-2",
    "choices": [
        {
            "finish_reason": "tool_calls",
            "message": {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_abc",
                        "type": "function",
                        "function": {
                            "name": ИНСТРУМЕНТ,
                            # Аргументы приходят строкой: таков формат.
                            "arguments": '{"check_in": "2027-01-10"}',
                        },
                    }
                ],
            },
        }
    ],
}

ОТВЕТ_ОТКАЗОМ = {
    "id": "gen-3",
    "choices": [
        {"finish_reason": "content_filter", "message": {"role": "assistant", "content": ""}}
    ],
    "usage": {"prompt_tokens": 30},
}


@dataclass
class ПодставнаяДоставка:
    """Доставка, отвечающая заданным состоянием и телом.

    Запоминает срок: он приходит снаружи, из остатка бюджета хода, и проверить,
    что поставщик не подставил свою константу, можно только так.
    """

    статус: int = 200
    тело: bytes = b"{}"
    исключение: Exception | None = None
    сроки: list[float] = field(default_factory=list)
    запросы: list[dict] = field(default_factory=list)

    def __call__(self, url: str, payload: dict, timeout_s: float, headers: dict):
        self.сроки.append(timeout_s)
        self.запросы.append(payload)
        if self.исключение is not None:
            raise self.исключение
        return self.статус, self.тело


def _тело(документ: dict) -> bytes:
    return json.dumps(документ, ensure_ascii=False).encode("utf-8")


ДОСТАВКИ = {
    testkit.MODE_OK: lambda: ПодставнаяДоставка(200, _тело(ОТВЕТ_ТЕКСТОМ)),
    testkit.MODE_TOOL_CALL: lambda: ПодставнаяДоставка(200, _тело(ОТВЕТ_ВЫЗОВОМ)),
    testkit.MODE_TIMEOUT: lambda: ПодставнаяДоставка(
        исключение=TransportTimeout("срок ожидания истёк")
    ),
    testkit.MODE_UNREACHABLE: lambda: ПодставнаяДоставка(
        исключение=TransportUnreachable("соединение не установлено")
    ),
    testkit.MODE_RATE_LIMIT: lambda: ПодставнаяДоставка(429, b'{"error":{}}'),
    testkit.MODE_SERVER_ERROR: lambda: ПодставнаяДоставка(503, b'{"error":{}}'),
    # Не JSON: ровно то, что приходит при обрыве потока.
    testkit.MODE_BAD_RESPONSE: lambda: ПодставнаяДоставка(200, b'{"choices": [{'),
    testkit.MODE_REFUSED: lambda: ПодставнаяДоставка(200, _тело(ОТВЕТ_ОТКАЗОМ)),
}


def поставщик(
    режим: str, доставка: ПодставнаяДоставка | None = None
) -> OpenRouterProvider:
    return OpenRouterProvider(
        api_key="ключ-для-теста-не-настоящий",
        model="модель-для-теста",
        transport=доставка if доставка is not None else ДОСТАВКИ[режим](),
    )


def build() -> testkit.ProviderKit:
    return testkit.ProviderKit(
        build=поставщик,
        request=запрос,
        tool_request=запрос_с_инструментом,
        tool_name=ИНСТРУМЕНТ,
    )
