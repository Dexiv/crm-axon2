"""Форма испытательного набора поставщика модели (задача R4-60-01 п. 6).

Контрактный набор один на все реализации — по образцу набора предметного
адаптера и по той же причине: тест, написанный под конкретного поставщика,
заменяемости не доказывает, а заменяемость поставщика требует ТЗ 3.2.2.

Набор проверяет **наблюдаемое через порт**: что отвечает `generate` при обычном
запросе, при шести видах отказа и при истечении срока. Как именно реализация
добивается нужного поведения — её дело, и тест об этом не спрашивает.

Шесть видов отказа заданы здесь списком, а не перечислены в каждом наборе:
совпадение их имён и есть то, что делает набор общим.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from axon.core.ports.llm_provider import LlmProvider, LlmRequest

#: Обычная работа: ответ получен.
MODE_OK = "ok"

#: Модель «думает» дольше отведённого бюджета хода.
MODE_TIMEOUT = "timeout"

#: Соединение не установлено.
MODE_UNREACHABLE = "unreachable"

#: Превышена частота обращений.
MODE_RATE_LIMIT = "rate_limit"

#: Поставщик ответил ошибкой на своей стороне.
MODE_SERVER_ERROR = "server_error"

#: Ответ получен, но разобрать его нельзя.
MODE_BAD_RESPONSE = "bad_response"

#: Поставщик отклонил запрос по своим правилам.
MODE_REFUSED = "refused"

#: Ответ содержит вызов инструмента вместо текста.
MODE_TOOL_CALL = "tool_call"

MODES = (
    MODE_OK,
    MODE_TIMEOUT,
    MODE_UNREACHABLE,
    MODE_RATE_LIMIT,
    MODE_SERVER_ERROR,
    MODE_BAD_RESPONSE,
    MODE_REFUSED,
    MODE_TOOL_CALL,
)


@dataclass(frozen=True)
class ProviderKit:
    """Данные, по которым контрактный набор проверяет одну реализацию."""

    #: Собрать поставщика, ведущего себя по заданному режиму.
    build: Callable[[str], LlmProvider]

    #: Обычный запрос к модели.
    request: Callable[[], LlmRequest]

    #: Запрос, в котором модели предложен инструмент.
    tool_request: Callable[[], LlmRequest]

    #: Имя инструмента, вызов которого вернёт режим `tool_call`.
    tool_name: str
