"""Внешний поставщик: состав запроса и разбор ответа (задача R4-60-02).

Контрактный набор проверяет поведение через порт. Здесь — то, что видно только
изнутри реализации: что именно уходит поставщику. Это важно ровно по двум
причинам — разделение инструкции и текста клиента (АИ-12) и срок, приходящий
снаружи, а не зашитый константой (К-4 п. 2).

Живого API здесь нет: доставка подставная. Против настоящего API разбор к этому
моменту не прогонялся — ключей ещё нет, и это записано в журнал расхождений, а
не выдано за проверенное.
"""

from __future__ import annotations

import json

from axon.providers import errors, testkit
from axon.providers.gemini.provider import GeminiProvider
from axon.providers.gemini.testkit import (
    ОТВЕТ_ТЕКСТОМ,
    ПодставнаяДоставка,
    поставщик,
)
from axon.providers.fake.testkit import запрос, запрос_с_инструментом
from axon.core.ports.llm_provider import (
    ChatMessage,
    CostSource,
    LlmRequest,
    Role,
    ToolSpec,
)


def test_инструкция_уходит_отдельным_полем_а_не_сообщением():
    """АИ-12: текст, попавший в инструкцию, переписывает права ассистента.

    У поставщика для инструкции есть собственное поле. Сложи мы её с текстом
    клиента в один список сообщений — разделение прав держалось бы только на
    порядке строк в этом списке.
    """
    доставка = ПодставнаяДоставка(200, b"{}")
    поставщик(testkit.MODE_OK, доставка).generate(запрос())

    тело = доставка.запросы[0]
    assert тело["system_instruction"]["parts"][0]["text"].startswith("Ты помощник")
    тексты_сообщений = [
        часть["text"] for с in тело["contents"] for часть in с["parts"]
    ]
    assert "Есть свободные номера?" in тексты_сообщений
    assert all("Ты помощник" not in т for т in тексты_сообщений)


def test_срок_приходит_из_запроса_а_не_задан_константой():
    """Своя константа таймаута у каждого вызова означала бы, что два
    исправления ответа гарантированно выводят ход за 60 с (К-4 п. 2)."""
    доставка = ПодставнаяДоставка(200, b"{}")
    поставщик(testkit.MODE_OK, доставка).generate(LlmRequest(system="s", timeout_s=7.5))
    assert доставка.сроки == [7.5]


def test_ключ_уходит_заголовком_и_не_попадает_в_тело():
    """Тело запроса цитируется в журнале при разборе ошибок: ключ из него
    пришлось бы вычищать, а невычищенный — утёк бы (АИ-2)."""
    доставка = ПодставнаяДоставка(200, b"{}")
    поставщик(testkit.MODE_OK, доставка).generate(запрос())
    assert "ключ-для-теста-не-настоящий" not in str(доставка.запросы[0])


def test_зерно_и_инструменты_доходят_до_поставщика():
    доставка = ПодставнаяДоставка(200, b"{}")
    поставщик(testkit.MODE_OK, доставка).generate(запрос_с_инструментом())

    тело = доставка.запросы[0]
    assert тело["generationConfig"]["seed"] == 42
    объявления = тело["tools"][0]["function_declarations"]
    assert [о["name"] for о in объявления] == ["search_offers"]


def test_схема_инструмента_чистится_от_неизвестных_поставщику_ключей():
    """Живой вызов 14.12.2026: `additionalProperties` — отказ 400 на весь запрос.

    Схемы инструментов собираются по JSON Schema (К-7), а поставщик читает лишь
    подмножество OpenAPI. Неизвестный ключ он не игнорирует, а отвергает — и ход
    оканчивается передачей сотруднику ещё до первого слова модели. Чистка
    рекурсивная: вложенное свойство ломает запрос так же, как верхнее.
    """
    доставка = ПодставнаяДоставка(200, b"{}")
    основа = запрос_с_инструментом()
    инструмент = ToolSpec(
        name="create_request",
        description="Создать заявку",
        parameters={
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "дата": {"type": "string", "format": "date", "title": "Дата"},
                "состав": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {"количество": {"type": "integer", "minimum": 1}},
                },
            },
            "required": ["дата"],
        },
    )
    поставщик(testkit.MODE_OK, доставка).generate(
        LlmRequest(
            system=основа.system,
            messages=основа.messages,
            tools=[инструмент],
            params=основа.params,
            timeout_s=основа.timeout_s,
        )
    )

    схема = доставка.запросы[0]["tools"][0]["function_declarations"][0]["parameters"]
    assert "additionalProperties" not in схема
    assert "additionalProperties" not in схема["properties"]["состав"]
    assert "title" not in схема["properties"]["дата"]
    assert схема["required"] == ["дата"]
    assert схема["properties"]["дата"]["format"] == "date"
    assert схема["properties"]["состав"]["properties"]["количество"]["minimum"] == 1


def test_подпись_рассуждения_возвращается_поставщику_вместе_с_вызовом():
    """Живой вызов 14.12.2026: история без подписи — отказ 400 на весь запрос.

    У рассуждающей модели вызов инструмента несёт подпись, и во втором круге
    поставщик требует её обратно. Потеряв подпись, ход с инструментами не
    доходит даже до ответа: первый круг удаётся, второй отвергается целиком.
    """
    ответ_с_вызовом = json.dumps(
        {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "functionCall": {"name": "search_offers", "args": {}},
                                "thoughtSignature": "подпись-поставщика",
                            }
                        ]
                    }
                }
            ]
        }
    ).encode("utf-8")
    доставка = ПодставнаяДоставка(200, ответ_с_вызовом)
    ответ = поставщик(testkit.MODE_OK, доставка).generate(запрос_с_инструментом())
    assert ответ.tool_calls[0].provider_state == "подпись-поставщика"

    # Второй круг: тот же вызов уходит обратно в историю.
    основа = запрос_с_инструментом()
    поставщик(testkit.MODE_OK, доставка).generate(
        LlmRequest(
            system=основа.system,
            messages=(
                *основа.messages,
                ChatMessage(role=Role.ASSISTANT, tool_calls=tuple(ответ.tool_calls)),
            ),
            tools=основа.tools,
            params=основа.params,
            timeout_s=основа.timeout_s,
        )
    )
    части_модели = [
        ч
        for с in доставка.запросы[1]["contents"]
        if с["role"] == "model"
        for ч in с["parts"]
    ]
    assert части_модели[0]["thoughtSignature"] == "подпись-поставщика"


def test_подпись_не_выдумывается_когда_поставщик_её_не_прислал():
    """Поставщик без понятия подписи оставляет поле пустым, и в историю
    уходит вызов без неё: сочинённая подпись — отказ поставщика."""
    ответ_без_подписи = json.dumps(
        {
            "candidates": [
                {"content": {"parts": [{"functionCall": {"name": "x", "args": {}}}]}}
            ]
        }
    ).encode("utf-8")
    доставка = ПодставнаяДоставка(200, ответ_без_подписи)
    ответ = поставщик(testkit.MODE_OK, доставка).generate(запрос_с_инструментом())
    assert ответ.tool_calls[0].provider_state is None

    основа = запрос_с_инструментом()
    поставщик(testkit.MODE_OK, доставка).generate(
        LlmRequest(
            system=основа.system,
            messages=(
                ChatMessage(role=Role.ASSISTANT, tool_calls=tuple(ответ.tool_calls)),
            ),
            params=основа.params,
            timeout_s=основа.timeout_s,
        )
    )
    часть = доставка.запросы[1]["contents"][0]["parts"][0]
    assert "thoughtSignature" not in часть


def test_токены_разбираются_а_стоимость_остаётся_неизвестной():
    """Тариф — настройка организации, и применяет его слой журнала, а не
    поставщик. Поставщик, назначающий цену, однажды разойдётся с прейскурантом."""
    ответ = поставщик(testkit.MODE_OK).generate(запрос())

    assert ответ.usage is not None
    assert ответ.usage.prompt_tokens == ОТВЕТ_ТЕКСТОМ["usageMetadata"]["promptTokenCount"]
    assert ответ.usage.completion_tokens == 18
    assert ответ.usage.cost_source is CostSource.UNKNOWN
    assert ответ.usage.cost_amount_minor is None


def test_отсутствие_ключа_не_выглядит_как_сбой_поставщика():
    """Настройки, которой нет, и неполадки — разные вещи, и в журнале прогонов
    их нельзя путать: первая чинится настройкой, вторая — ожиданием."""
    ответ = GeminiProvider(api_key="", transport=ПодставнаяДоставка()).generate(запрос())
    assert ответ.error_code == errors.MODEL_AUTH


def test_ответ_без_частей_считается_нечитаемым():
    """Ответ без текста и без вызова инструмента обработать нечем, и выдавать
    его за пустую реплику нельзя: ассистент отправил бы клиенту пустоту."""
    доставка = ПодставнаяДоставка(
        200, b'{"candidates":[{"content":{"parts":[]},"finishReason":"STOP"}]}'
    )
    ответ = поставщик(testkit.MODE_OK, доставка).generate(запрос())
    assert ответ.error_code == errors.MODEL_BAD_RESPONSE


def test_неизвестное_состояние_http_не_обрушивает_ход():
    доставка = ПодставнаяДоставка(418, b"nope")
    ответ = поставщик(testkit.MODE_OK, доставка).generate(запрос())
    assert ответ.error_code == errors.MODEL_BAD_RESPONSE
