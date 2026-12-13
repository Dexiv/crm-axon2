"""Данные контрактного набора для внешнего поставщика (задача R4-60-02).

Режимы задаются **подставной доставкой**: она возвращает те состояния HTTP и те
тела ответа, которые поставщик вернул бы в каждом из шести случаев отказа.
Обращения к живому API здесь нет и быть не должно — проверка таймаута по
настоящей сети стоила бы денег и не воспроизводилась бы.

Тела ответов записаны по опубликованному формату `generateContent`. Именно этим
набор и защищает от расхождения разбора с форматом поставщика: изменится формат —
изменить придётся и записанные тела, а значит расхождение станет видно.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from axon.providers import testkit
from axon.providers.fake.testkit import запрос, запрос_с_инструментом
from axon.providers.gemini.provider import GeminiProvider
from axon.providers.gemini.transport import TransportTimeout, TransportUnreachable

ИНСТРУМЕНТ = "search_offers"

ОТВЕТ_ТЕКСТОМ = {
    "candidates": [
        {
            "content": {
                "role": "model",
                "parts": [{"text": "Свободен стандартный номер"}],
            },
            "finishReason": "STOP",
        }
    ],
    "usageMetadata": {"promptTokenCount": 120, "candidatesTokenCount": 18},
}

ОТВЕТ_ВЫЗОВОМ = {
    "candidates": [
        {
            "content": {
                "role": "model",
                "parts": [
                    {
                        "functionCall": {
                            "name": ИНСТРУМЕНТ,
                            "args": {"check_in": "2027-01-10"},
                        }
                    }
                ],
            },
            "finishReason": "STOP",
        }
    ]
}

ОТВЕТ_ОТКАЗОМ = {
    "candidates": [{"content": {"parts": []}, "finishReason": "SAFETY"}],
    "usageMetadata": {"promptTokenCount": 30},
}


@dataclass
class ПодставнаяДоставка:
    """Доставка, отвечающая заданным состоянием и телом.

    Запоминает, с каким сроком её позвали: срок приходит снаружи, из остатка
    бюджета хода, и проверить, что поставщик не подставил свою константу, можно
    только так (ТЗ роли R4, раздел 6.1 п. 3).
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
    testkit.MODE_BAD_RESPONSE: lambda: ПодставнаяДоставка(200, b'{"candidates": [{'),
    testkit.MODE_REFUSED: lambda: ПодставнаяДоставка(200, _тело(ОТВЕТ_ОТКАЗОМ)),
}


def поставщик(режим: str, доставка: ПодставнаяДоставка | None = None) -> GeminiProvider:
    return GeminiProvider(
        api_key="ключ-для-теста-не-настоящий",
        model="gemini-2.0-flash",
        transport=доставка if доставка is not None else ДОСТАВКИ[режим](),
    )


def build() -> testkit.ProviderKit:
    return testkit.ProviderKit(
        build=поставщик,
        request=запрос,
        tool_request=запрос_с_инструментом,
        tool_name=ИНСТРУМЕНТ,
    )
