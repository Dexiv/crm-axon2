"""Порт поставщика языковой модели (ADR-0003, ТЗ роли R4 раздел 6.1).

Ядро знает только этот интерфейс и ни одной реализации. Из этого следует
требование ТЗ 3.2.2: поставщик заменяется настройкой или другой реализацией того
же протокола — внешний API, второй внешний API, локальная модель, заглушка, — и
модели клиентов, заявок и диалогов при этом не меняются вовсе.

Три решения, записанные в типах, а не в договорённостях:

* **расход неизвестен — значит неизвестен.** `Usage` не даёт собрать себя с
  нулевой стоимостью при `cost_source = unknown`: такая запись означала бы, что
  вызов был бесплатным, и смета на 180 зачётных прогонов сошлась бы в ноль
  (АИ-11, ТЗ 6.3.2). Проверка стоит в самом DTO, потому что соблазн подставить
  ноль возникает в каждой реализации по отдельности;
* **таймаут приходит снаружи.** Реализация не владеет собственной константой: она
  получает остаток бюджета хода. Своя константа у каждого вызова означала бы, что
  два исправления ответа гарантированно выводят ход за 60 с (К-4 п. 2);
* **текст клиента и системная инструкция — разные поля.** Смешать их нельзя не
  потому, что «так аккуратнее», а потому что инструкция задаёт права ассистента:
  текст, попавший в неё, эти права переписывает (АИ-12, ТЗ 3.3.2).

Параметры генерации сведены в `params_hash`: без него прогоны невоспроизводимы —
по журналу нельзя сказать, той же ли моделью и с той же ли температурой получен
ответ (ТЗ 6.1). Дробные параметры хранятся `Decimal`, а не `float`: двоичная
дробь даёт разное представление `0.7` на разных машинах, и хеш разошёлся бы на
ровном месте.

Модуль на стандартной библиотеке: `core.ports` — это интерфейсы (ADR-0022).
"""

from __future__ import annotations

import hashlib
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum
from typing import Any


class Role(StrEnum):
    """Кто говорит. Системной роли здесь нет: инструкция — отдельное поле."""

    USER = "user"
    ASSISTANT = "assistant"
    TOOL = "tool"


class CostSource(StrEnum):
    """Откуда известна стоимость вызова (К-9).

    `tariff_calc` — посчитано по тарифу из числа токенов; `measured` — сообщено
    самим поставщиком. Третье значение означает, что стоимость неизвестна, и
    тогда суммы нет вовсе.
    """

    MEASURED = "measured"
    TARIFF_CALC = "tariff_calc"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class ChatMessage:
    """Реплика разговора.

    Несёт не только текст: ход с инструментами состоит из чередования «модель
    попросила вызвать» и «вот что вернул инструмент». Выразить это текстом
    нельзя — поставщик различает такие сообщения по виду, а не по содержанию, и
    модель, не увидевшая собственного вызова в истории, повторит его.
    """

    role: Role
    content: str = ""
    #: Вызовы, которые модель запросила этой репликой (роль `assistant`).
    tool_calls: tuple["ToolCall", ...] = ()
    #: Для роли `tool`: на какой вызов это ответ и как назывался инструмент.
    tool_call_id: str | None = None
    tool_name: str | None = None


@dataclass(frozen=True)
class ToolSpec:
    """Описание инструмента для модели (К-7).

    Порождается из профиля и этапа сценария, а не пишется руками: список
    доступных операций — это настройка организации, и расходиться с ней
    описание не вправе.
    """

    name: str
    description: str
    #: Схема аргументов в терминах JSON Schema, собранная из полей профиля.
    parameters: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ToolCall:
    """Вызов инструмента, запрошенный моделью.

    Аргументы здесь — то, что **предложила модель**, а не то, что будет
    исполнено: между предложением и исполнением стоит серверный валидатор прав,
    тенанта, этапа и типов (К-7). Поле названо `arguments`, а не `args`, чтобы
    это различие не стёрлось в сокращении.
    """

    id: str
    name: str
    arguments: dict[str, Any] = field(default_factory=dict)
    #: Непрозрачный след поставщика, относящийся к этому вызову.
    #:
    #: Порт не знает, что внутри, и не вправе это читать или сочинять: он
    #: обязуется вернуть строку тем же поставщику вместе с вызовом, когда вызов
    #: уходит обратно в историю. Поле есть потому, что у рассуждающих моделей
    #: вызов инструмента несёт подпись, и поставщик отвергает историю, в которой
    #: подписи нет (замер 14.12.2026: Gemini отвечает 400 на весь запрос).
    #: Ядро при этом остаётся нейтральным: поставщик без такого понятия
    #: оставляет поле пустым, и ничего не меняется.
    provider_state: str | None = None


@dataclass(frozen=True)
class Usage:
    """Расход вызова. Неизвестное остаётся неизвестным (АИ-11)."""

    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    cost_amount_minor: int | None = None
    cost_currency: str | None = None
    cost_source: CostSource = CostSource.UNKNOWN

    def __post_init__(self) -> None:
        if isinstance(self.cost_amount_minor, float):
            raise TypeError(
                "Стоимость задана числом с плавающей точкой: деньги хранятся "
                "целым в минимальных единицах (АИ-8)"
            )
        if self.cost_source is CostSource.UNKNOWN:
            if self.cost_amount_minor is not None:
                raise ValueError(
                    "Стоимость указана, а источник её — «неизвестно». Либо она "
                    "известна, либо её нет: третьего не дано (АИ-11)"
                )
        elif self.cost_amount_minor is None or not self.cost_currency:
            raise ValueError(
                f"Источник стоимости {self.cost_source}, но самой суммы или "
                f"валюты нет. Ноль вместо неизвестного запрещён (АИ-11), а "
                f"сумма без валюты не означает ничего"
            )


@dataclass(frozen=True)
class GenerationParams:
    """Параметры генерации. Входят в `params_hash` (ТЗ 6.1)."""

    temperature: Decimal = Decimal("0.2")
    top_p: Decimal = Decimal("0.95")
    #: Предел выходных токенов. Современные модели тратят его и на
    #: рассуждение: на простом вопросе 93 токена из 97 ушли туда (замер
    #: 14.12.2026). Запас поэтому заметный — иначе ответ обрывается на
    #: середине, а оборванная фраза хуже молчания.
    max_tokens: int = 4096
    #: Если поставщик поддерживает воспроизводимость по зерну.
    seed: int | None = None

    def __post_init__(self) -> None:
        for имя in ("temperature", "top_p"):
            значение = getattr(self, имя)
            if isinstance(значение, float):
                raise TypeError(
                    f"Параметр {имя} задан числом с плавающей точкой: двоичная "
                    f"дробь представляется по-разному, и params_hash разошёлся "
                    f"бы между машинами (ТЗ 6.1)"
                )


@dataclass(frozen=True)
class LlmRequest:
    """Запрос к модели.

    `system` собирается только из кода и профиля. Ни одна строка клиента сюда не
    попадает — для неё есть `messages` (АИ-12).
    """

    system: str
    messages: list[ChatMessage] = field(default_factory=list)
    tools: list[ToolSpec] = field(default_factory=list)
    params: GenerationParams = field(default_factory=GenerationParams)
    #: Остаток бюджета хода в секундах, а не константа реализации (К-4 п. 2).
    timeout_s: float = 30.0


@dataclass(frozen=True)
class LlmResponse:
    """Ответ модели либо описание отказа.

    Отказ приходит значением, а не исключением: сбой поставщика не обязан
    обрушивать ход — по К-4 п. 4 он переводится в передачу диалога сотруднику, а
    CRM продолжает работать (АИ-14).
    """

    text: str | None = None
    tool_calls: list[ToolCall] = field(default_factory=list)
    #: `None` означает «расход неизвестен», то есть `cost_source = unknown`.
    usage: Usage | None = None
    latency_ms: int = 0
    #: Код отказа поставщика; `None` — ответ получен.
    error_code: str | None = None
    timed_out: bool = False

    @property
    def failed(self) -> bool:
        return self.error_code is not None


class LlmProvider(ABC):
    """Поставщик языковой модели."""

    #: Имя поставщика для `LlmCallRecord.provider`.
    name: str
    #: Имя и версия модели для `LlmCallRecord.model`.
    model: str

    @abstractmethod
    def generate(self, req: LlmRequest) -> LlmResponse:
        """Получить ответ модели. Исключений наружу не выпускает."""


def params_hash(params: GenerationParams, *, model: str) -> str:
    """Отпечаток условий генерации: модель плюс параметры (К-9, ТЗ 6.1).

    Модель входит в отпечаток наравне с параметрами: та же температура на другой
    модели — это другие условия прогона, и объединять такие прогоны в один
    расчёт нельзя.

    Дробные значения берутся строкой нормализованного `Decimal`, а не числом:
    `0.2` и `0.20` — одно значение, и отпечаток у них обязан совпасть.
    """
    слепок = {
        "model": model,
        "temperature": str(params.temperature.normalize()),
        "top_p": str(params.top_p.normalize()),
        "max_tokens": params.max_tokens,
        "seed": params.seed,
    }
    байты = json.dumps(слепок, sort_keys=True, ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(байты).hexdigest()
