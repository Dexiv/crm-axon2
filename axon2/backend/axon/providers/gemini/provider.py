"""Поставщик Gemini: подключение внешней модели по HTTP (задача R4-60-02).

Основной поставщик зачётных прогонов по ADR-0003: прототип AXON-1 работал на
Gemini, и результаты опубликованной статьи получены на нём. Сопоставимость с
прежними измерениями — причина выбора, а не привычка.

Что эта реализация обязана держать, и чего не держит ни одна библиотека за неё:

* **ни одного исключения наружу.** Шесть видов отказа превращаются в
  `LlmResponse.error_code`. Сбой поставщика — штатное событие для хода: по К-4
  п. 4 он ведёт к передаче диалога сотруднику, а CRM продолжает работать
  (АИ-14). Исключение вместо кода обрушило бы ход и оставило клиента в молчании;
* **расход только измеренный.** Если поставщик не сообщил число токенов, в
  журнал уходит «неизвестно», а не ноль и не оценка (АИ-11). Оценка по длине
  текста выглядит как измерение и портит смету;
* **ключ не попадает ни в журнал, ни в сообщение об ошибке.** Он передаётся
  заголовком и нигде больше не упоминается: ошибка поставщика цитируется в
  журнале, и ключ из неё пришлось бы вычищать.

Отдельно о проверке. Разбор ответа написан по опубликованному формату
`generateContent` и проверен на записанных ответах; против живого API он к этому
моменту **не прогонялся** — ключей ещё нет (критерий 60.9 ждёт их). Это записано
в журнал расхождений, а не выдано за проверенное.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any

from axon.providers import errors
from axon.providers.gemini.transport import (
    Transport,
    TransportTimeout,
    TransportUnreachable,
    UrllibTransport,
)
from axon.core.ports.llm_provider import (
    ChatMessage,
    CostSource,
    LlmProvider,
    LlmRequest,
    LlmResponse,
    Role,
    ToolCall,
    Usage,
)

logger = logging.getLogger(__name__)

БАЗОВЫЙ_АДРЕС = "https://generativelanguage.googleapis.com/v1beta"
#: Модель по умолчанию. Имя проверено живым вызовом 14.12.2026: прежнее
#: (`gemini-2.0-flash`) поставщик снял и сам подсказал замену в теле ответа.
МОДЕЛЬ_ПО_УМОЛЧАНИЮ = "gemini-3.8-flash"

#: Роли в терминах поставщика. У него их две: «пользователь» и «модель»; ответ
#: инструмента приходит ролью пользователя отдельной частью сообщения.
РОЛЬ_ПОСТАВЩИКА = {
    Role.USER: "user",
    Role.ASSISTANT: "model",
    Role.TOOL: "user",
}

#: Причины остановки, означающие отказ по правилам поставщика, а не ответ.
ОТКАЗ_ПО_ПРАВИЛАМ = frozenset({"SAFETY", "BLOCKLIST", "PROHIBITED_CONTENT", "SPII"})

#: Причина остановки «кончился предел выходных токенов». Текст при этом есть,
#: но он оборван, и выдавать его за ответ нельзя.
ОБРЫВ = "MAX_TOKENS"

#: Ключи схемы параметров, которые поставщик принимает. Он читает не JSON Schema
#: целиком, а подмножество OpenAPI: лишний ключ — не предупреждение, а отказ 400
#: по всему запросу. Пропускаем известное, остальное отбрасываем молча.
КЛЮЧИ_СХЕМЫ = frozenset(
    {
        "type",
        "format",
        "description",
        "nullable",
        "enum",
        "items",
        "properties",
        "required",
        "minimum",
        "maximum",
        "minItems",
        "maxItems",
        "minLength",
        "maxLength",
        "pattern",
        "anyOf",
        "default",
    }
)


class GeminiProvider(LlmProvider):
    """Внешняя модель Gemini через HTTP."""

    name = "gemini"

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
            # Отсутствие ключа — не «временная недоступность», а настройка,
            # которой нет. Отдельный код нужен, чтобы в журнале это не выглядело
            # как сбой на стороне поставщика.
            return LlmResponse(error_code=errors.MODEL_AUTH)

        адрес = f"{self.base_url}/models/{self.model}:generateContent"
        начало = time.monotonic()
        try:
            код, тело = self._отправить(
                адрес,
                self._запрос(req),
                req.timeout_s,
                {"x-goog-api-key": self.api_key},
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
        отказ = _код_по_состоянию(код)
        if отказ is not None:
            logger.warning(
                "Поставщик %s ответил %s: %s", self.name, код, тело[:200]
            )
            return LlmResponse(error_code=отказ, latency_ms=задержка)
        return self._ответ(тело, задержка)

    # ─────────────────────────── сборка запроса ───────────────────────────

    def _запрос(self, req: LlmRequest) -> dict[str, Any]:
        """Тело запроса. Системная инструкция — отдельным полем (АИ-12).

        Отдельное поле здесь не формальность: у поставщика оно и правда
        отдельное, и сложи мы инструкцию с текстом клиента в один список
        сообщений, разделение прав держалось бы только на порядке строк.
        """
        тело: dict[str, Any] = {
            "contents": [_сообщение(с) for с in req.messages],
            "generationConfig": {
                # Параметры уходят строками `Decimal`, приведёнными к числу: сам
                # `Decimal` в JSON не сериализуется, а `float` даёт разное
                # представление на разных машинах — поэтому преобразование здесь
                # одно и на границе, а не по всему коду.
                "temperature": float(req.params.temperature),
                "topP": float(req.params.top_p),
                "maxOutputTokens": req.params.max_tokens,
            },
        }
        if req.system:
            тело["system_instruction"] = {"parts": [{"text": req.system}]}
        if req.params.seed is not None:
            тело["generationConfig"]["seed"] = req.params.seed
        бюджет = _бюджет_рассуждения()
        if бюджет is not None:
            # Современные модели тратят выходной предел и время ещё и на
            # рассуждение. Замер 14.12.2026: без настройки 42 с и 322 токена
            # мыслей, с нулевым бюджетом — 31 с и мыслей нет. При сроке хода в
            # 60 с (ТЗ 3.4.2) это разница между «успели» и «не успели».
            тело["generationConfig"]["thinkingConfig"] = {"thinkingBudget": бюджет}
        if req.tools:
            тело["tools"] = [
                {
                    "function_declarations": [
                        {
                            "name": и.name,
                            "description": и.description,
                            "parameters": _схема(и.parameters),
                        }
                        for и in req.tools
                    ]
                }
            ]
        return тело

    # ─────────────────────────── разбор ответа ───────────────────────────

    def _ответ(self, тело: bytes, задержка_мс: int) -> LlmResponse:
        try:
            документ = json.loads(тело.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            # Не JSON или оборванный поток. Это расхождение с форматом
            # поставщика, а не неполадка: повтор не поможет, поможет правка.
            logger.error("Поставщик %s вернул неразбираемый ответ", self.name)
            return LlmResponse(
                error_code=errors.MODEL_BAD_RESPONSE, latency_ms=задержка_мс
            )
        if not isinstance(документ, dict):
            return LlmResponse(
                error_code=errors.MODEL_BAD_RESPONSE, latency_ms=задержка_мс
            )

        кандидаты = документ.get("candidates") or []
        if not кандидаты:
            # Ни одного кандидата — поставщик отклонил запрос. Причина, если
            # названа, лежит в `promptFeedback`.
            причина = (документ.get("promptFeedback") or {}).get("blockReason")
            return LlmResponse(
                error_code=errors.MODEL_REFUSED if причина else errors.MODEL_BAD_RESPONSE,
                latency_ms=задержка_мс,
                usage=_расход(документ),
            )

        кандидат = кандидаты[0] if isinstance(кандидаты[0], dict) else {}
        if кандидат.get("finishReason") == ОБРЫВ:
            # Текст сохраняется в ответе: он пойдёт в журнал попытки, и по нему
            # видно, на чём модель остановилась. Но наружу это отказ, а не
            # ответ — иначе клиент получит оборванную фразу.
            return LlmResponse(
                text=_текст_частей(кандидат),
                error_code=errors.MODEL_TRUNCATED,
                latency_ms=задержка_мс,
                usage=_расход(документ),
            )
        if кандидат.get("finishReason") in ОТКАЗ_ПО_ПРАВИЛАМ:
            return LlmResponse(
                error_code=errors.MODEL_REFUSED,
                latency_ms=задержка_мс,
                usage=_расход(документ),
            )

        куски = ((кандидат.get("content") or {}).get("parts")) or []
        тексты: list[str] = []
        вызовы: list[ToolCall] = []
        for номер, кусок in enumerate(куски):
            if not isinstance(кусок, dict):
                continue
            if isinstance(кусок.get("text"), str):
                тексты.append(кусок["text"])
            вызов = кусок.get("functionCall")
            if isinstance(вызов, dict) and isinstance(вызов.get("name"), str):
                аргументы = вызов.get("args")
                вызовы.append(
                    ToolCall(
                        # Поставщик не присваивает вызову идентификатора, а
                        # ответ инструмента связывать с вызовом чем-то надо.
                        # Номер части устойчив в пределах ответа — этого
                        # достаточно, и выдумывать случайный нельзя: он
                        # сломал бы воспроизводимость прогона.
                        id=f"{вызов['name']}#{номер}",
                        name=вызов["name"],
                        arguments=аргументы if isinstance(аргументы, dict) else {},
                        # Подпись рассуждения лежит рядом с вызовом, а не внутри
                        # него, и обязана вернуться поставщику вместе с ним.
                        provider_state=(
                            кусок["thoughtSignature"]
                            if isinstance(кусок.get("thoughtSignature"), str)
                            else None
                        ),
                    )
                )

        текст = "\n".join(т for т in тексты if т.strip())
        if not текст and not вызовы:
            return LlmResponse(
                error_code=errors.MODEL_BAD_RESPONSE,
                latency_ms=задержка_мс,
                usage=_расход(документ),
            )
        return LlmResponse(
            text=текст or None,
            tool_calls=вызовы,
            usage=_расход(документ),
            latency_ms=задержка_мс,
        )


# ─────────────────────────── вспомогательное ───────────────────────────


def _схема(узел: Any) -> Any:
    """Схема параметров инструмента в том виде, который принимает поставщик.

    Схемы инструментов пишутся по JSON Schema (К-7) и содержат ключи, которых
    поставщик не знает: `additionalProperties: false` он отвергает отказом 400
    на весь запрос. Выбрасывать такие ключи безопасно: запрет лишних полей
    держится на нашей проверке аргументов, а не на подсказке модели — модель
    может прислать что угодно в любом случае, и разбирает это валидатор.

    Отбор идёт по разрешённым ключам, а не по запрещённым: список неизвестного
    поставщику заранее неизвестен нам, а список понятого — известен.

    Под `properties` лежат имена полей, а не ключи схемы: там отбирать нечего, и
    фильтр, применённый к ним, вычистил бы сами поля инструмента.
    """
    if isinstance(узел, dict):
        отобранное: dict[str, Any] = {}
        for ключ, значение in узел.items():
            if ключ not in КЛЮЧИ_СХЕМЫ:
                continue
            if ключ == "properties" and isinstance(значение, dict):
                отобранное[ключ] = {имя: _схема(поле) for имя, поле in значение.items()}
            else:
                отобранное[ключ] = _схема(значение)
        return отобранное
    if isinstance(узел, list):
        return [_схема(элемент) for элемент in узел]
    return узел


def _сообщение(сообщение: ChatMessage) -> dict[str, Any]:
    """Реплика разговора в формате поставщика.

    Три вида: обычный текст, запрос модели на вызов инструмента и ответ
    инструмента. Последние два поставщик различает по виду части сообщения, а
    не по тексту: модель, не увидевшая в истории собственного вызова, повторит
    его, а не прочитает ответ.
    """
    if сообщение.tool_calls:
        return {
            "role": РОЛЬ_ПОСТАВЩИКА[Role.ASSISTANT],
            "parts": [_вызов_инструмента(в) for в in сообщение.tool_calls],
        }
    if сообщение.role is Role.TOOL:
        return {
            "role": РОЛЬ_ПОСТАВЩИКА[Role.TOOL],
            "parts": [
                {
                    "functionResponse": {
                        "name": сообщение.tool_name or "tool",
                        # Ответ инструмента уходит объектом: поставщик ждёт
                        # именно объект, а строку показал бы модели как текст
                        # неизвестного происхождения.
                        "response": _ответ_инструмента(сообщение.content),
                    }
                }
            ],
        }
    return {
        "role": РОЛЬ_ПОСТАВЩИКА[сообщение.role],
        "parts": [{"text": сообщение.content}],
    }


def _вызов_инструмента(вызов: ToolCall) -> dict[str, Any]:
    """Вызов модели, возвращаемый ей же в историю.

    Подпись рассуждения уходит обратно нетронутой. Без неё поставщик отвергает
    запрос целиком (замер 14.12.2026: 400 `missing a thought_signature`), то
    есть ход с инструментами не доходит даже до ответа. Подпись непрозрачна: её
    нельзя ни прочитать, ни сочинить — только вернуть ту же.
    """
    часть: dict[str, Any] = {
        "functionCall": {"name": вызов.name, "args": вызов.arguments}
    }
    if вызов.provider_state:
        часть["thoughtSignature"] = вызов.provider_state
    return часть


def _ответ_инструмента(содержимое: str) -> dict[str, Any]:
    try:
        разобрано = json.loads(содержимое)
    except (ValueError, TypeError):
        return {"result": содержимое}
    return разобрано if isinstance(разобрано, dict) else {"result": разобрано}


def _текст_частей(кандидат: dict[str, Any]) -> str | None:
    части = ((кандидат.get("content") or {}).get("parts")) or []
    собрано = "\n".join(
        к["text"] for к in части if isinstance(к, dict) and isinstance(к.get("text"), str)
    ).strip()
    return собрано or None


def _мс(начало: float) -> int:
    return int((time.monotonic() - начало) * 1000)


def _код_по_состоянию(код: int) -> str | None:
    """Код отказа по состоянию HTTP. `None` — ответ получен."""
    if 200 <= код < 300:
        return None
    if код == 429:
        return errors.MODEL_RATE_LIMIT
    if код in (401, 403):
        return errors.MODEL_AUTH
    if код == 404:
        # Модели с таким именем у поставщика нет. Чинится настройкой, а не
        # повтором и не правкой разбора.
        return errors.MODEL_NOT_FOUND
    if 500 <= код < 600:
        return errors.MODEL_SERVER_ERROR
    # Прочие четырёхсотые — несогласие поставщика с самим запросом: повтор его
    # не исправит, и это именно расхождение формата, а не неполадка.
    return errors.MODEL_BAD_RESPONSE


def _расход(документ: dict[str, Any]) -> Usage | None:
    """Расход по сведениям поставщика. Нет сведений — нет расхода (АИ-11).

    Стоимость здесь не считается даже при известных токенах: тариф — это
    настройка организации, он меняется, и его применение — дело учёта расхода, а
    не поставщика. Поэтому `cost_source` остаётся `unknown`, а тарифный расчёт
    делает слой журнала, выставляя `tariff_calc`.
    """
    сведения = документ.get("usageMetadata")
    if not isinstance(сведения, dict):
        return None
    запрос = сведения.get("promptTokenCount")
    ответ = сведения.get("candidatesTokenCount")
    # Токены рассуждения тарифицируются как выходные и входят в предел
    # `maxOutputTokens`. Не сложи мы их с ответом — смета прогонов оказалась бы
    # заниженной в разы: на простом вопросе рассуждение заняло 93 токена из 97
    # (замер 14.12.2026).
    размышления = сведения.get("thoughtsTokenCount")
    выход = None
    if isinstance(ответ, int) or isinstance(размышления, int):
        выход = (ответ if isinstance(ответ, int) else 0) + (
            размышления if isinstance(размышления, int) else 0
        )
    if not isinstance(запрос, int) and выход is None:
        return None
    return Usage(
        prompt_tokens=запрос if isinstance(запрос, int) else None,
        completion_tokens=выход,
        cost_source=CostSource.UNKNOWN,
    )


def _бюджет_рассуждения() -> int | None:
    """Сколько токенов модели разрешено потратить на рассуждение.

    `None` означает «не вмешиваться»: модель решает сама. Ноль выключает
    рассуждение. Настройка нужна потому, что рассуждение оплачивается как
    выходные токены и расходует срок хода, а для короткого уточняющего вопроса
    оно не окупается.
    """
    from django.conf import settings

    значение = getattr(settings, "AXON_GEMINI_THINKING_BUDGET", "")
    if значение in ("", None):
        return None
    try:
        return int(значение)
    except (TypeError, ValueError):
        return None


def _ключ_из_настроек() -> str:
    from django.conf import settings

    return getattr(settings, "AXON_GEMINI_API_KEY", "") or ""


def _модель_из_настроек() -> str:
    from django.conf import settings

    return getattr(settings, "AXON_GEMINI_MODEL", "") or МОДЕЛЬ_ПО_УМОЛЧАНИЮ
