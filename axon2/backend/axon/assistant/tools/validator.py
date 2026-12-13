"""Серверная проверка вызова инструмента (К-7, ТЗ 3.2.3, задача R4-60-07).

Между тем, что предложила модель, и тем, что исполнит система, стоит эта
проверка. Она не вспомогательная: **модель — недоверенный источник**. Её можно
уговорить текстом клиента, она ошибается в разборе и предлагает то, чего профиль
не позволяет. Описания инструментов (`specs.py`) — подсказка модели, а не
преграда: следовать схеме она не обязана.

Пять видов отказа, каждый со своим кодом, потому что действия по ним разные:

| Код | Что случилось | Что делать |
|---|---|---|
| `unknown_tool` | инструмента нет вовсе | ошибка в описаниях либо выдумка модели |
| `not_in_profile` | операции нет в профиле организации | настроить профиль |
| `not_allowed_at_stage` | операция есть, но не на этом этапе | довести разговор до нужного этапа |
| `invalid_arguments` | аргументы не прошли проверку К-1.1 | переспросить клиента |
| `missing_arguments` | не хватает обязательного аргумента | переспросить клиента |

Отказ **возвращается модели**, а не прячется: она должна понять, почему вызов
не состоялся, и либо переспросить клиента, либо позвать человека. Молчаливый
отказ заставил бы её повторять то же самое до исчерпания попыток.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Iterable, Mapping, Sequence

from axon.assistant.tools import specs
from axon.core.dialog.aggregate import HANDOFF_REASONS
from axon.core.ports.llm_provider import ToolCall
from axon.core.profile.values import validate_values

CODE_UNKNOWN_TOOL = "unknown_tool"
CODE_NOT_IN_PROFILE = "not_in_profile"
CODE_NOT_ALLOWED_AT_STAGE = "not_allowed_at_stage"
CODE_INVALID_ARGUMENTS = "invalid_arguments"
CODE_MISSING_ARGUMENTS = "missing_arguments"


@dataclass(frozen=True)
class ToolRejection:
    """Почему вызов не исполнен. Уходит модели и в журнал хода."""

    code: str
    message: str
    #: Поле или аргумент, к которому относится отказ, если он один.
    field: str | None = None

    def as_payload(self) -> dict[str, Any]:
        """Отказ в виде, который увидит модель.

        Ни идентификаторов, ни внутренних подробностей: модель получает причину
        и имя аргумента, не более. Всё остальное — в журнал.
        """
        данные: dict[str, Any] = {"error": self.code, "message": self.message}
        if self.field:
            данные["field"] = self.field
        return данные


def validate_call(
    вызов: ToolCall,
    *,
    fields: Sequence[Mapping[str, Any]],
    profile_operations: Iterable[str],
    stage_operations: Iterable[str],
    today: date,
) -> ToolRejection | None:
    """Проверить вызов. `None` означает «можно исполнять»."""
    имя = вызов.name
    if имя not in specs.ВСЕ:
        return ToolRejection(
            CODE_UNKNOWN_TOOL, f"Инструмента {имя!r} не существует"
        )

    if имя in specs.ПРЕДМЕТНЫЕ:
        if имя not in set(profile_operations):
            return ToolRejection(
                CODE_NOT_IN_PROFILE,
                f"Операция {имя!r} не включена в профиль организации",
            )
        if имя not in set(stage_operations):
            return ToolRejection(
                CODE_NOT_ALLOWED_AT_STAGE,
                f"Операция {имя!r} не разрешена на текущем этапе разговора",
            )

    аргументы = вызов.arguments if isinstance(вызов.arguments, dict) else {}
    return _аргументы(имя, аргументы, fields, today)


def _аргументы(
    имя: str,
    аргументы: Mapping[str, Any],
    fields: Sequence[Mapping[str, Any]],
    today: date,
) -> ToolRejection | None:
    обязательные = {
        "quote": ("offer_id",),
        "create_booking": ("offer_id",),
        "operation_status": ("operation_ref",),
        "create_request": ("values",),
        "update_request": ("request_id", "values"),
        "handoff": ("reason_code",),
    }.get(имя, ())

    for ключ in обязательные:
        значение = аргументы.get(ключ)
        if значение is None or (isinstance(значение, str) and not значение.strip()):
            return ToolRejection(
                CODE_MISSING_ARGUMENTS, f"Не хватает аргумента {ключ!r}", field=ключ
            )

    if имя == "handoff":
        причина = аргументы.get("reason_code")
        if причина not in HANDOFF_REASONS:
            # Перечень причин закрытый (К-4.2): выдуманная причина не даст
            # сотруднику понять, что произошло.
            return ToolRejection(
                CODE_INVALID_ARGUMENTS,
                f"Причина {причина!r} не входит в перечень",
                field="reason_code",
            )
        return None

    # Значения полей заявки проверяются описанием профиля (К-1.1). Это та самая
    # преграда между предложением модели и записью: «30 февраля» и «гостей
    # 9999» останавливаются здесь.
    значения = _значения(имя, аргументы)
    нарушения = validate_values(значения, fields, today=today)
    if нарушения:
        первое = нарушения[0]
        return ToolRejection(
            CODE_INVALID_ARGUMENTS, первое.message, field=первое.path
        )
    return None


def _значения(имя: str, аргументы: Mapping[str, Any]) -> dict[str, Any]:
    """Какие аргументы вызова являются значениями полей профиля.

    У одних инструментов это вложенный объект `values`, у других — сами
    аргументы за вычетом служебных. Служебные перечислены явно: ссылка на
    вариант и ссылка на операцию полями профиля не являются и проверяются
    адаптером, а не схемой заявки.
    """
    if имя in ("create_request", "update_request"):
        значения = аргументы.get("values")
        return dict(значения) if isinstance(значения, Mapping) else {}
    служебные = {"offer_id", "operation_ref", "request_id", "values"}
    return {к: з for к, з in аргументы.items() if к not in служебные}
