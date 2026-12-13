"""Второй внешний поставщик языковой модели (ADR-0003, задача R4-60-02).

Зачем вторая внешняя реализация, когда первая работает. ТЗ 3.2.2 требует
заменяемости поставщика: она должна быть свойством системы, а не обещанием.
Одна реализация плюс заглушка этого не доказывают — заглушку писали мы сами и
под собственный порт, поэтому она согласна на любой контракт. Доказывает это
вторая реализация **чужого** формата, прошедшая тот же контрактный набор.

Формат здесь иной во всём существенном:

* переписка идёт плоским списком сообщений, и системная инструкция — первое
  сообщение в нём, а не отдельное поле. Разделение прав (АИ-12) при этом не
  держится на порядке строк: инструкция уходит с ролью `system`, и поставщик
  различает роли, а не позиции;
* аргументы вызова инструмента приходят **строкой JSON внутри ответа**, а не
  объектом: их приходится разбирать, и разбор может не удаться;
* причина остановки приходит отдельным полем `finish_reason`, а не признаком
  в содержимом.

Ни одно из этих отличий не протекло в ядро: ход работает через порт и не знает,
какой из двух поставщиков исполняет вызов.

Ключ в коде отсутствует: он приходит из окружения сервера (АИ-2).
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from axon.core.ports.llm_provider import (
    ChatMessage,
    LlmProvider,
    LlmRequest,
    LlmResponse,
    Role,
    ToolCall,
    Usage,
)
from axon.providers import errors
from axon.providers.http import (
    Transport,
    TransportTimeout,
    TransportUnreachable,
    UrllibTransport,
    код_отказа,
)

logger = logging.getLogger(__name__)

#: Точка входа API. Совместима по формату с OpenAI chat completions.
БАЗОВЫЙ_АДРЕС = "https://openrouter.ai/api/v1"

#: Модель по умолчанию. Взята из перечня `/api/v1/models` замером 14.12.2026, а
#: не по памяти: перечень бесплатных моделей меняется, и выдуманное имя дало бы
#: отказ «модели нет» вместо работы. Отбор шёл в три приёма: поддержка
#: инструментов (без неё ход невозможен), длина контекста и живая проверка
#: вызова инструмента на русском. Из шести проверенных пять вызвали инструмент
#: верно, одна ответила отказом по частоте — она и была первым кандидатом, и
#: по этому отказу выбор сменился.
МОДЕЛЬ_ПО_УМОЛЧАНИЮ = "nvidia/nemotron-3.5-super-vl:free"

#: Роли в формате поставщика.
РОЛЬ_ПОСТАВЩИКА = {
    Role.USER: "user",
    Role.ASSISTANT: "assistant",
    Role.TOOL: "tool",
}

#: Причина остановки «сработал фильтр содержимого»: отказ по правилам
#: поставщика, а не ответ.
ОТКАЗ_ПО_ПРАВИЛАМ = frozenset({"content_filter"})

#: Причина остановки «кончился предел выходных токенов»: текст есть, но оборван.
ОБРЫВ = "length"


class OpenRouterProvider(LlmProvider):
    """Внешняя модель через OpenRouter по HTTP."""

    name = "openrouter"

    def __init__(
        self,
        api_key: str | None = None,
        *,
        model: str | None = None,
        transport: Transport | None = None,
        base_url: str = БАЗОВЫЙ_АДРЕС,
    ) -> None:
        self.api_key = api_key if api_key is not None else _ключ_из_настроек()
        self.model = model or _модель_из_настроек()
        self.base_url = base_url
        self._отправить = transport if transport is not None else UrllibTransport()

    # ─────────────────────────── вызов ───────────────────────────

    def generate(self, req: LlmRequest) -> LlmResponse:
        if not self.api_key:
            return LlmResponse(error_code=errors.MODEL_AUTH)

        начало = time.monotonic()
        try:
            код, тело = self._отправить(
                f"{self.base_url}/chat/completions",
                self._запрос(req),
                req.timeout_s,
                {"Authorization": f"Bearer {self.api_key}"},
            )
        except TransportTimeout:
            return LlmResponse(
                error_code=errors.MODEL_TIMEOUT,
                timed_out=True,
                latency_ms=_мс(начало),
            )
        except TransportUnreachable:
            return LlmResponse(
                error_code=errors.MODEL_UNREACHABLE, latency_ms=_мс(начало)
            )
        except Exception:  # noqa: BLE001 — наружу исключений не выпускаем
            logger.exception("Поставщик %s: неожиданный сбой доставки", self.name)
            return LlmResponse(
                error_code=errors.MODEL_UNREACHABLE, latency_ms=_мс(начало)
            )

        задержка = _мс(начало)
        отказ = код_отказа(код)
        if отказ is not None:
            logger.warning("Поставщик %s ответил %s: %s", self.name, код, тело[:200])
            return LlmResponse(error_code=отказ, latency_ms=задержка)
        return self._ответ(тело, задержка)

    # ─────────────────────────── сборка запроса ───────────────────────────

    def _запрос(self, req: LlmRequest) -> dict[str, Any]:
        """Тело запроса.

        Системная инструкция — первое сообщение с ролью `system`: отдельного
        поля у поставщика нет. Права при этом разделены ролью, а не положением
        в списке (АИ-12): текст клиента уходит с ролью `user`, и переставить их
        местами нельзя — роль остаётся при сообщении.
        """
        сообщения: list[dict[str, Any]] = []
        if req.system:
            сообщения.append({"role": "system", "content": req.system})
        сообщения.extend(_сообщение(с) for с in req.messages)

        тело: dict[str, Any] = {
            "model": self.model,
            "messages": сообщения,
            # `Decimal` в JSON не сериализуется, приведение одно и на границе.
            "temperature": float(req.params.temperature),
            "top_p": float(req.params.top_p),
            "max_tokens": req.params.max_tokens,
        }
        if req.params.seed is not None:
            тело["seed"] = req.params.seed
        if req.tools:
            тело["tools"] = [
                {
                    "type": "function",
                    "function": {
                        "name": и.name,
                        "description": и.description,
                        "parameters": и.parameters,
                    },
                }
                for и in req.tools
            ]
        return тело

    # ─────────────────────────── разбор ответа ───────────────────────────

    def _ответ(self, тело: bytes, задержка_мс: int) -> LlmResponse:
        try:
            документ = json.loads(тело.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            logger.error("Поставщик %s вернул неразбираемый ответ", self.name)
            return LlmResponse(
                error_code=errors.MODEL_BAD_RESPONSE, latency_ms=задержка_мс
            )
        if not isinstance(документ, dict):
            return LlmResponse(
                error_code=errors.MODEL_BAD_RESPONSE, latency_ms=задержка_мс
            )

        расход = _расход(документ)
        выборы = документ.get("choices") or []
        if not выборы or not isinstance(выборы[0], dict):
            # Посредник отвечает двухсотым и с полем `error` внутри: у него
            # запрос удался, а у модели за ним — нет. Для хода это такой же
            # нечитаемый ответ, и выдавать его за молчание модели нельзя.
            logger.error(
                "Поставщик %s ответил без выбора: %s",
                self.name,
                str(документ.get("error"))[:200],
            )
            return LlmResponse(
                error_code=errors.MODEL_BAD_RESPONSE,
                latency_ms=задержка_мс,
                usage=расход,
            )

        выбор = выборы[0]
        причина = выбор.get("finish_reason")
        if причина in ОТКАЗ_ПО_ПРАВИЛАМ:
            return LlmResponse(
                error_code=errors.MODEL_REFUSED,
                latency_ms=задержка_мс,
                usage=расход,
            )

        сообщение = выбор.get("message") or {}
        содержимое = сообщение.get("content")
        текст = содержимое.strip() if isinstance(содержимое, str) else ""

        if причина == ОБРЫВ:
            # Текст оборван на середине. Отдавать его клиенту нельзя: «Да,» —
            # это обещание, которое обрывается (тот же разбор, что у первого
            # поставщика). Текст сохраняется в ответе для журнала, наружу идёт
            # отказ.
            return LlmResponse(
                text=текст or None,
                error_code=errors.MODEL_TRUNCATED,
                latency_ms=задержка_мс,
                usage=расход,
            )

        вызовы, разбор_удался = _вызовы(сообщение.get("tool_calls"))
        if not разбор_удался:
            # Аргументы пришли строкой, и строка не разобралась. Исполнить вызов
            # с выдуманными аргументами нельзя, и подставить пустые — тоже:
            # пустое не равно неизвестному (АИ-11), а валидатор принял бы их за
            # намерение модели. Поэтому это нечитаемый ответ, а не вызов.
            logger.error(
                "Поставщик %s прислал вызов с неразбираемыми аргументами", self.name
            )
            return LlmResponse(
                error_code=errors.MODEL_BAD_RESPONSE,
                latency_ms=задержка_мс,
                usage=расход,
            )

        if not текст and not вызовы:
            return LlmResponse(
                error_code=errors.MODEL_BAD_RESPONSE,
                latency_ms=задержка_мс,
                usage=расход,
            )
        return LlmResponse(
            text=текст or None,
            tool_calls=вызовы,
            usage=расход,
            latency_ms=задержка_мс,
        )


# ─────────────────────────── вспомогательное ───────────────────────────


def _сообщение(сообщение: ChatMessage) -> dict[str, Any]:
    """Реплика разговора в формате поставщика.

    Вызов инструмента уходит обратно с тем же идентификатором, который прислал
    поставщик: ответ инструмента связывается с вызовом именно по нему, и
    перенумеровать их нельзя — модель перестанет понимать, на что получен ответ.
    """
    if сообщение.tool_calls:
        return {
            "role": РОЛЬ_ПОСТАВЩИКА[Role.ASSISTANT],
            "content": сообщение.content or None,
            "tool_calls": [
                {
                    "id": в.id,
                    "type": "function",
                    "function": {
                        "name": в.name,
                        # Аргументы уходят строкой: таков формат поставщика.
                        "arguments": json.dumps(в.arguments, ensure_ascii=False),
                    },
                }
                for в in сообщение.tool_calls
            ],
        }
    if сообщение.role is Role.TOOL:
        return {
            "role": РОЛЬ_ПОСТАВЩИКА[Role.TOOL],
            "tool_call_id": сообщение.tool_call_id or "",
            "content": сообщение.content,
        }
    return {
        "role": РОЛЬ_ПОСТАВЩИКА[сообщение.role],
        "content": сообщение.content,
    }


def _вызовы(сырые: Any) -> tuple[list[ToolCall], bool]:
    """Вызовы инструментов из ответа и признак того, что разбор удался.

    Признак возвращается отдельно, а не подменяется пустым списком: «модель не
    звала инструментов» и «модель позвала, но мы не поняли как» — разные
    события, и второе обязано кончиться отказом, а не тишиной.
    """
    if not сырые:
        return [], True
    if not isinstance(сырые, list):
        return [], False

    разобранные: list[ToolCall] = []
    for номер, вызов in enumerate(сырые):
        if not isinstance(вызов, dict):
            return [], False
        функция = вызов.get("function")
        if not isinstance(функция, dict) or not isinstance(функция.get("name"), str):
            return [], False
        сырые_аргументы = функция.get("arguments")
        if сырые_аргументы in (None, ""):
            аргументы: dict[str, Any] = {}
        elif isinstance(сырые_аргументы, dict):
            аргументы = сырые_аргументы
        elif isinstance(сырые_аргументы, str):
            try:
                разобрано = json.loads(сырые_аргументы)
            except ValueError:
                return [], False
            if not isinstance(разобрано, dict):
                return [], False
            аргументы = разобрано
        else:
            return [], False

        опознание = вызов.get("id")
        разобранные.append(
            ToolCall(
                # Идентификатор присваивает поставщик. Своего не придумываем:
                # он уйдёт обратно, и выдуманный разорвёт связь вызова с
                # ответом. Запасной нужен лишь на случай, когда поставщик его
                # не прислал, и выводится из номера, а не из случайности.
                id=опознание
                if isinstance(опознание, str) and опознание
                else f"{функция['name']}#{номер}",
                name=функция["name"],
                arguments=аргументы,
            )
        )
    return разобранные, True


def _расход(документ: dict[str, Any]) -> Usage | None:
    """Расход вызова. Стоимость остаётся неизвестной (АИ-11).

    Поставщик умеет присылать и стоимость, но применяет тариф слой журнала: он
    знает тариф организации, а поставщик — нет. Подставить сюда чужую цифру
    значило бы записать в отчёт расход, посчитанный не по тарифу.
    """
    расход = документ.get("usage")
    if not isinstance(расход, dict):
        return None
    запрос = расход.get("prompt_tokens")
    ответ = расход.get("completion_tokens")
    if not isinstance(запрос, int) and not isinstance(ответ, int):
        return None
    return Usage(
        prompt_tokens=запрос if isinstance(запрос, int) else None,
        completion_tokens=ответ if isinstance(ответ, int) else None,
    )


def _мс(начало: float) -> int:
    return int((time.monotonic() - начало) * 1000)


def _ключ_из_настроек() -> str:
    from django.conf import settings

    return getattr(settings, "AXON_OPENROUTER_API_KEY", "") or ""


def _модель_из_настроек() -> str:
    from django.conf import settings

    return getattr(settings, "AXON_OPENROUTER_MODEL", "") or МОДЕЛЬ_ПО_УМОЛЧАНИЮ
