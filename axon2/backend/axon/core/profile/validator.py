"""Проверка документа профиля по схеме К-1 (задача R3-30-03).

Отвечает на вопрос «правильно ли устроен документ»: типы, обязательные разделы,
пределы, допустимые ограничения у каждого типа поля. На вопрос «можно ли его
опубликовать» отвечает другой код — семантические проверки К-2 п. 5 (классы
P1–P5), им нужны реестр адаптеров и перекрёстные ссылки, которых у схемы нет.

Разделение не формальное. Структурная проверка не ходит никуда и годится для
чернового сохранения: черновик разрешено хранить невалидным (ТЗ 3.1.3),
а публиковать — нет.

О зависимости от `jsonschema`. ADR-0022 требует, чтобы `core.profile` обходился
стандартной библиотекой, и причина названа прямо: интерпретатор сценария не
должен иметь доступа к файловой системе, сети и ORM (АИ-4). Контракт К-1 при этом
предписывает проверку по JSON Schema Draft 2020-12. Писать свой проверяльщик
схемы было бы хуже по всем статьям, поэтому библиотека используется здесь, в
валидаторе, и не используется в интерпретаторе — он остаётся на стандартной
библиотеке. Расхождение с формулировкой ADR записано в журнал (пункт Р-29).

Формат пути ошибки — `fields[3].constraints.min` (ADR-0019 и задача R3-30-03):
по нему интерфейс подсвечивает конкретное поле формы, а не весь документ.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from functools import lru_cache
from typing import Any, Iterable

from jsonschema import Draft202012Validator
from jsonschema.exceptions import ValidationError

from axon.core.profile import limits, schema_builder

# Ключевые слова схемы, нарушение которых означает именно превышение предела,
# а не неверную форму документа. Для них код ошибки другой (ТЗ 3.1.6).
LIMIT_KEYWORDS = frozenset({"maxLength", "maxItems", "maximum", "exclusiveMaximum"})

CODE_VALIDATION = "E_VALIDATION"
CODE_LIMIT = "E_LIMIT_EXCEEDED"


@dataclass(frozen=True)
class Violation:
    """Одно нарушение: что не так и где именно.

    `klass` заполняется только проверками публикации (P1…P5 из К-2 п. 5):
    структурной проверке класс не нужен, у неё он всегда один.
    """

    code: str
    path: str
    message: str
    klass: str = ""

    def __str__(self) -> str:
        место = self.path or "<корень документа>"
        начало = f"[{self.klass}] " if self.klass else ""
        return f"{начало}{место}: {self.message}"


@dataclass(frozen=True)
class ValidationReport:
    violations: tuple[Violation, ...]

    @property
    def ok(self) -> bool:
        return not self.violations

    def __bool__(self) -> bool:
        return self.ok


@lru_cache(maxsize=1)
def _validator() -> Draft202012Validator:
    """Проверяльщик по собранной схеме.

    Схема берётся у построителя, а не из файла: файл — это выгрузка для
    фронтенда, и читать его здесь значило бы поставить проверку сервера в
    зависимость от того, не забыли ли перегенерировать выгрузку.
    """
    схема = schema_builder.build()
    Draft202012Validator.check_schema(схема)
    return Draft202012Validator(схема)


def format_path(части: Iterable[Any]) -> str:
    """`['fields', 3, 'constraints', 'min']` → `fields[3].constraints.min`."""
    куски: list[str] = []
    for часть in части:
        if isinstance(часть, int):
            куски.append(f"[{часть}]")
        else:
            куски.append(f".{часть}" if куски else str(часть))
    return "".join(куски)


def _code_for(ошибка: ValidationError) -> str:
    return CODE_LIMIT if ошибка.validator in LIMIT_KEYWORDS else CODE_VALIDATION


# ─────────────────────── безопасность образцов ───────────────────────

# Приёмы, дающие экспоненциальный разбор или выходящие за задачу проверки
# значения поля. Список намеренно короткий и консервативный: цель — не доказать
# безопасность образца, а не пропустить известные опасные формы.
_ВЛОЖЕННЫЙ_КВАНТИФИКАТОР = re.compile(r"\([^()]*[*+][^()]*\)\s*[*+]")

#: Группа из повторяющихся вариантов: `(a|a)*`, `(a|ab)*`.
#:
#: Опасна тем же, чем вложенный квантификатор, но выглядит иначе: совпадение
#: можно получить несколькими путями, и при отказе разбор перебирает их все.
#: Найдено набором CODE-09 — прежняя проверка знала только форму `(a+)+`.
_ПОВТОР_ВАРИАНТОВ = re.compile(r"\([^()]*\|[^()]*\)\s*[*+]")

#: Повторение группы, содержащей `.` или класс с квантификатором: `(.*a){20}`.
#:
#: Счётный повтор выглядит безобидно — число конечное, — но каждая итерация
#: умножает число путей разбора, и двадцать итераций дают миллионы.
_СЧЁТНЫЙ_ПОВТОР_ГРУППЫ = re.compile(r"\([^()]*[.\]][*+][^()]*\)\s*\{\d+")

_ОПАСНЫЕ_ФОРМЫ: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        _ВЛОЖЕННЫЙ_КВАНТИФИКАТОР,
        "вложенный квантификатор вида (a+)+ даёт экспоненциальный разбор",
    ),
    (
        _ПОВТОР_ВАРИАНТОВ,
        "повторение группы вариантов вида (a|a)* даёт экспоненциальный разбор",
    ),
    (
        _СЧЁТНЫЙ_ПОВТОР_ГРУППЫ,
        "счётное повторение группы с точкой вида (.*a){20} даёт перебор путей",
    ),
    (re.compile(r"\\[1-9]"), "обратные ссылки запрещены"),
    (re.compile(r"\(\?="), "просмотр вперёд запрещён"),
    (re.compile(r"\(\?!"), "отрицательный просмотр вперёд запрещён"),
    (re.compile(r"\(\?<"), "просмотр назад запрещён"),
)


def check_pattern(образец: str) -> str | None:
    """Проверить образец поля типа `text`. Возвращает причину отказа либо `None`.

    Схема это проверить не может: с её точки зрения образец — обычная строка.
    А между тем образец приходит из интерфейса настройки и применяется к тексту
    клиента, то есть к недоверенному вводу. Образец с экспоненциальным разбором
    превращает одно сообщение в остановку обработчика.

    Проверка **консервативная и не исчерпывающая**: она ловит известные опасные
    формы, а не доказывает безопасность. Честнее сказать это здесь, чем создать
    впечатление гарантии.
    """
    if len(образец) > limits.MAX_TITLE_LEN:
        return f"образец длиннее {limits.MAX_TITLE_LEN} символов"
    for форма, причина in _ОПАСНЫЕ_ФОРМЫ:
        if форма.search(образец):
            return причина
    try:
        re.compile(образец)
    except re.error as сбой:
        return f"образец не разбирается: {сбой}"
    return None


def _pattern_violations(payload: dict[str, Any]) -> list[Violation]:
    нарушения: list[Violation] = []
    поля = payload.get("fields")
    if not isinstance(поля, list):
        return нарушения
    for индекс, поле in enumerate(поля):
        if not isinstance(поле, dict):
            continue
        ограничения = поле.get("constraints")
        if not isinstance(ограничения, dict):
            continue
        образец = ограничения.get("pattern")
        if not isinstance(образец, str):
            continue
        причина = check_pattern(образец)
        if причина is not None:
            нарушения.append(
                Violation(
                    code=CODE_VALIDATION,
                    path=f"fields[{индекс}].constraints.pattern",
                    message=причина,
                )
            )
    return нарушения


# ─────────────────────────── вход ───────────────────────────


def validate_profile(payload: Any) -> ValidationReport:
    """Проверить документ профиля. Нарушения — по возрастанию пути.

    Порядок устойчив: один и тот же документ даёт один и тот же список. Без
    этого сообщение об ошибке менялось бы от запуска к запуску, и ни тест, ни
    человек не смогли бы на него опереться.
    """
    if not isinstance(payload, dict):
        return ValidationReport(
            (
                Violation(
                    code=CODE_VALIDATION,
                    path="",
                    message="Профиль должен быть объектом JSON",
                ),
            )
        )

    нарушения = [
        Violation(
            code=_code_for(ошибка),
            path=format_path(ошибка.absolute_path),
            message=ошибка.message,
        )
        for ошибка in _validator().iter_errors(payload)
    ]
    нарушения.extend(_pattern_violations(payload))
    нарушения.sort(key=lambda н: (н.path, н.message))
    return ValidationReport(tuple(нарушения))
