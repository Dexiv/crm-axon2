"""Предпросмотр черновика перед публикацией (задача R3-60-05, ТЗ 3.1.3).

Предпросмотр отвечает на вопрос «что получится, если это опубликовать», и
отвечает **до** публикации, а не после. Без него администратор узнаёт о
недостижимом этапе и забытом поле из разговора с клиентом.

Главное свойство: предпросмотр **ничего не пишет**. Ни версии, ни заявки, ни
диалога. Проверка, оставляющая следы, перестаёт быть проверкой — её начинают
бояться, а пугливый администратор настройку не проверяет вовсе.

Что считается:

* **граф этапов** — какие этапы есть, с какого начинается разговор и куда можно
  попасть. Недостижимый этап — не ошибка публикации (класс запрета его не
  ловит), но почти всегда ошибка настройки: поля, привязанные к нему, никто
  никогда не заполнит;
* **поля по этапам** — где что спрашивается, и какие поля ни к одному этапу не
  привязаны;
* **возможности адаптера** — что профиль просит и что адаптер умеет. Лишнее
  профиль не опубликует (класс P5), но увидеть это надо раньше отказа;
* **сводка по разделам** — услуги, валюта, часовой пояс: то, на что смотрят
  глазами.

Модуль чистый: ни ORM, ни сети (ADR-0022, АИ-4). Возможности адаптера приходят
аргументом — каталог спрашивает вызывающий.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

#: Предикат, который не смотрит ни на поля, ни на операции: переход по нему
#: доступен всегда. Нужен графу: именно он связывает начальный этап со вторым.
ВСЕГДА = "always"


@dataclass(frozen=True)
class StagePreview:
    """Этап: что на нём спрашивают и что на нём можно делать."""

    code: str
    title: str
    fields: tuple[str, ...]
    operations: tuple[str, ...]
    reachable: bool


@dataclass
class Preview:
    """Сводка по черновику. Пустые списки означают «нечего показать»."""

    stages: list[StagePreview] = field(default_factory=list)
    unreachable_stages: list[str] = field(default_factory=list)
    orphan_fields: list[str] = field(default_factory=list)
    missing_capabilities: list[str] = field(default_factory=list)
    services: list[str] = field(default_factory=list)
    currency: str = ""
    timezone: str = ""
    field_count: int = 0
    pii_field_count: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "stages": [
                {
                    "code": э.code,
                    "title": э.title,
                    "fields": list(э.fields),
                    "operations": list(э.operations),
                    "reachable": э.reachable,
                }
                for э in self.stages
            ],
            "unreachable_stages": list(self.unreachable_stages),
            "orphan_fields": list(self.orphan_fields),
            "missing_capabilities": list(self.missing_capabilities),
            "services": list(self.services),
            "currency": self.currency,
            "timezone": self.timezone,
            "field_count": self.field_count,
            "pii_field_count": self.pii_field_count,
        }


def build_preview(
    payload: Mapping[str, Any],
    *,
    capabilities: frozenset[str] = frozenset(),
) -> Preview:
    """Собрать сводку по документу профиля."""
    сценарий = payload.get("scenario") or {}
    этапы = сценарий.get("stages") or []
    поля = payload.get("fields") or []

    достижимые = _достижимые(сценарий)
    по_этапам = _поля_по_этапам(поля)
    коды_этапов = [
        э.get("code") for э in этапы if isinstance(э, dict) and isinstance(э.get("code"), str)
    ]

    сводка = Preview(
        stages=[
            StagePreview(
                code=э["code"],
                title=str(э.get("title") or э["code"]),
                fields=tuple(по_этапам.get(э["code"], ())),
                operations=tuple(
                    о for о in (э.get("operations") or []) if isinstance(о, str)
                ),
                reachable=э["code"] in достижимые,
            )
            for э in этапы
            if isinstance(э, dict) and isinstance(э.get("code"), str)
        ],
        unreachable_stages=[к for к in коды_этапов if к not in достижимые],
        orphan_fields=sorted(
            п.get("code")
            for п in поля
            if isinstance(п, dict)
            and isinstance(п.get("code"), str)
            and п.get("stage") not in коды_этапов
        ),
        services=[
            str(у.get("title") or у.get("code"))
            for у in (payload.get("services") or [])
            if isinstance(у, dict)
        ],
        currency=str((payload.get("meta") or {}).get("currency") or ""),
        timezone=str((payload.get("meta") or {}).get("timezone") or ""),
        field_count=len([п for п in поля if isinstance(п, dict)]),
        pii_field_count=len(
            [п for п in поля if isinstance(п, dict) and п.get("pii") is True]
        ),
    )

    запрошено = {о for о in (payload.get("operations") or []) if isinstance(о, str)}
    if capabilities:
        # Пустой набор возможностей означает «каталог не спросили», а не
        # «адаптер ничего не умеет»: иначе предпросмотр без каталога показывал
        # бы все операции отсутствующими и пугал бы администратора зря.
        сводка.missing_capabilities = sorted(запрошено - set(capabilities))
    return сводка


def _достижимые(сценарий: Mapping[str, Any]) -> set[str]:
    """Этапы, до которых можно дойти от начального.

    Обход по переходам, а не по списку этапов: этап, в который не ведёт ни один
    переход, существует в документе, но недостижим в разговоре — и поля,
    привязанные к нему, не будут заполнены никогда.
    """
    начальный = сценарий.get("initial_stage")
    if not isinstance(начальный, str):
        return set()

    переходы: dict[str, set[str]] = {}
    for переход in сценарий.get("transitions") or []:
        if not isinstance(переход, dict):
            continue
        откуда, куда = переход.get("from"), переход.get("to")
        if isinstance(откуда, str) and isinstance(куда, str):
            переходы.setdefault(откуда, set()).add(куда)

    достижимые = {начальный}
    очередь = [начальный]
    while очередь:
        текущий = очередь.pop()
        for следующий in переходы.get(текущий, ()):
            if следующий not in достижимые:
                достижимые.add(следующий)
                очередь.append(следующий)
    return достижимые


def _поля_по_этапам(поля) -> dict[str, list[str]]:
    по_этапам: dict[str, list[str]] = {}
    for поле in поля:
        if not isinstance(поле, dict):
            continue
        этап, код = поле.get("stage"), поле.get("code")
        if isinstance(этап, str) and isinstance(код, str):
            по_этапам.setdefault(этап, []).append(код)
    return по_этапам
