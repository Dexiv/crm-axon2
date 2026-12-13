"""Интерпретатор сценария и проверка значений полей (К-1.1, К-1.2, АИ-4).

Набор чистый: ни базы, ни сети, ни часов. Это не удобство, а условие — от
интерпретатора зависит, какие инструменты получит модель на текущем этапе, и
проверять такое поведение надо воспроизводимо.

Главное, что здесь доказывается: **настройка профиля не исполняет код**. Язык
условий закрытый (АИ-4), и попытка пронести в него выражение остаётся просто
непонятым условием, а не выполняется.
"""

from __future__ import annotations

from datetime import date, timedelta

import pytest

from axon.core.profile.scenario import (
    TurnState,
    current_stage,
    evaluate,
    is_filled,
    stage_operations,
)
from axon.core.profile.values import validate_values

СЕГОДНЯ = date(2027, 4, 14)


def состояние(**поля) -> TurnState:
    операции = поля.pop("операции", ())
    return TurnState(field_values=поля, succeeded_operations=frozenset(операции))


# ─────────────────────────── предикаты К-1.2 ───────────────────────────


def test_заполненность_полей():
    assert evaluate({"field_filled": "a"}, состояние(a="текст")) is True
    assert evaluate({"field_filled": "a"}, состояние(a="   ")) is False
    assert evaluate({"field_filled": "a"}, состояние()) is False


def test_ложь_считается_заполненным_значением():
    """ADR-0020: обязательность логического поля — «значение задано», а не
    «значение истинно». Иначе нельзя выразить обязательный осознанный отказ."""
    assert is_filled(False) is True
    assert evaluate({"field_filled": "согласие"}, состояние(согласие=False)) is True
    assert (
        evaluate({"field_equals": {"field": "согласие", "value": True}},
                 состояние(согласие=False))
        is False
    )


def test_сравнение_числа_и_строки():
    """Клиент мог назвать «3», а в условии стоять 3 — для человека это одно."""
    условие = {"field_equals": {"field": "guests", "value": 3}}
    assert evaluate(условие, состояние(guests="3")) is True
    assert evaluate(условие, состояние(guests=3)) is True
    assert evaluate(условие, состояние(guests=4)) is False


def test_да_не_равно_единице():
    """`True` в Python равно единице: без отдельной ветки «да» совпало бы с «1»."""
    assert (
        evaluate({"field_equals": {"field": "x", "value": 1}}, состояние(x=True))
        is False
    )


def test_все_обязательные_заполнены():
    условие = {"all_required_filled": ["check_in", "check_out"]}
    assert evaluate(условие, состояние(check_in="2027-04-14", check_out="2027-04-20"))
    assert not evaluate(условие, состояние(check_in="2027-04-14"))


def test_значение_из_перечня_и_успешная_операция():
    assert evaluate({"field_in": {"field": "тип", "values": ["lux", "std"]}},
                    состояние(тип="std"))
    assert not evaluate({"field_in": {"field": "тип", "values": ["lux"]}},
                        состояние(тип="std"))
    assert evaluate({"operation_succeeded": "create_booking"},
                    состояние(операции=["create_booking"]))
    assert not evaluate({"operation_succeeded": "create_booking"}, состояние())


def test_комбинаторы_и_отрицание():
    состояние_ = состояние(a="да", b="нет")
    assert evaluate({"all_of": [{"field_filled": "a"}, {"field_filled": "b"}]}, состояние_)
    assert evaluate({"any_of": [{"field_filled": "нет"}, {"field_filled": "a"}]}, состояние_)
    assert evaluate({"not": {"field_filled": "нет"}}, состояние_)
    assert evaluate({"always": True}, состояние())


@pytest.mark.parametrize(
    "подделка",
    [
        {"eval": "__import__('os').system('rm -rf /')"},
        {"field_equals": {"field": "a", "value": {"$gt": 0}}},
        {"all_of": "не список"},
        {"field_filled": "a", "always": True},  # два ключа сразу
        "строка вместо условия",
        None,
    ],
)
def test_чужое_условие_не_выполняется_и_ничего_не_исполняет(подделка):
    """АИ-4: язык условий закрытый. Непонятое условие остаётся невыполненным —
    разговор стоит на прежнем этапе, где разрешено меньше."""
    assert evaluate(подделка, состояние(a="да")) is False


# ─────────────────────────── текущий этап ───────────────────────────


СЦЕНАРИЙ = {
    "initial_stage": "greet",
    "stages": [
        {"code": "greet", "title": "Приветствие", "operations": []},
        {"code": "collect", "title": "Сбор", "operations": ["search_offers", "quote"]},
        {"code": "confirm", "title": "Оформление", "operations": ["create_booking"]},
    ],
    "transitions": [
        {"from": "greet", "to": "collect", "when": {"always": True}},
        {
            "from": "collect",
            "to": "confirm",
            "when": {"all_required_filled": ["check_in", "check_out"]},
        },
    ],
}


def test_этап_считается_от_начала_по_значениям():
    assert current_stage(СЦЕНАРИЙ, состояние()) == "collect"
    assert (
        current_stage(СЦЕНАРИЙ, состояние(check_in="2027-04-14", check_out="2027-04-20"))
        == "confirm"
    )


def test_этап_откатывается_когда_клиент_стёр_значение():
    """Этап считается заново, а не хранится: сохранённый разошёлся бы с полями
    при первом же исправлении клиента."""
    полное = состояние(check_in="2027-04-14", check_out="2027-04-20")
    assert current_stage(СЦЕНАРИЙ, полное) == "confirm"
    неполное = состояние(check_in="2027-04-14", check_out=None)
    assert current_stage(СЦЕНАРИЙ, неполное) == "collect"


def test_кольцо_переходов_не_закручивает_ход():
    кольцо = {
        "initial_stage": "a",
        "stages": [{"code": "a"}, {"code": "b"}],
        "transitions": [
            {"from": "a", "to": "b", "when": {"always": True}},
            {"from": "b", "to": "a", "when": {"always": True}},
        ],
    }
    assert current_stage(кольцо, состояние()) in ("a", "b")


def test_операции_этапа_и_отказ_по_умолчанию():
    assert stage_operations(СЦЕНАРИЙ, "collect") == ("search_offers", "quote")
    assert stage_operations(СЦЕНАРИЙ, "greet") == ()
    # Этапа нет — ни одной операции: неизвестный этап не даёт больше прав, чем
    # известный и пустой.
    assert stage_operations(СЦЕНАРИЙ, "нет такого") == ()
    assert stage_operations(СЦЕНАРИЙ, None) == ()


# ─────────────────────────── значения полей К-1.1 ───────────────────────────


ПОЛЯ = [
    {"code": "note", "type": "text", "constraints": {"min_len": 2, "max_len": 10}},
    {"code": "guests", "type": "number", "constraints": {"min": 1, "max": 4, "scale": 0}},
    {"code": "check_in", "type": "date", "constraints": {"min": "today"}},
    {"code": "at", "type": "datetime", "constraints": {}},
    {"code": "agree", "type": "boolean", "constraints": {}},
    {
        "code": "kind",
        "type": "enum",
        "constraints": {"options": [{"code": "std"}, {"code": "lux"}], "multiple": False},
    },
]


def проверить(**значения) -> list[str]:
    return [н.path for н in validate_values(значения, ПОЛЯ, today=СЕГОДНЯ)]


def test_годные_значения_проходят():
    assert проверить(
        note="привет",
        guests=3,
        check_in=СЕГОДНЯ.isoformat(),
        at="2027-04-14T10:00:00+06:00",
        agree=False,
        kind="std",
    ) == []


def test_поля_которого_нет_в_профиле_не_существует():
    """Набор полей — настройка организации, и придумывать поле на лету нельзя."""
    assert проверить(выдуманное="значение") == ["выдуманное"]


def test_дата_словом_не_проходит():
    """Ключевое слово `format` в схеме не проверяется, поэтому разбор (журнал Р-16)."""
    assert проверить(check_in="завтра") == ["check_in"]


def test_дата_в_прошлом_отвергается_по_сегодня_из_параметра():
    вчера = (СЕГОДНЯ - timedelta(days=1)).isoformat()
    assert проверить(check_in=вчера) == ["check_in"]
    # «Сегодня» приходит параметром: модуль не смотрит на часы сервера (АИ-9).
    assert validate_values(
        {"check_in": вчера}, ПОЛЯ, today=СЕГОДНЯ - timedelta(days=2)
    ) == []


def test_числовые_ограничения():
    assert проверить(guests=0) == ["guests"]
    assert проверить(guests=5) == ["guests"]
    assert проверить(guests="3") == []          # строкой — но числом
    assert проверить(guests="много") == ["guests"]
    assert проверить(guests=2.5) == ["guests"]  # шкала 0 — только целое


def test_да_не_проходит_как_число():
    """Иначе «guests: да» стало бы одним гостем вместо отказа."""
    assert проверить(guests=True) == ["guests"]


def test_время_без_пояса_отвергается():
    """Момент без пояса означает разное время в разных местах (АИ-9)."""
    assert проверить(at="2027-04-14T10:00:00") == ["at"]


def test_перечисление_и_логическое():
    assert проверить(kind="нет такого") == ["kind"]
    assert проверить(kind=["std", "lux"]) == ["kind"]  # multiple = false
    assert проверить(agree="да") == ["agree"]


def test_пустое_значение_это_очистка_а_не_ошибка():
    """Клиент вправе стереть ранее названное: он мог ошибиться."""
    assert проверить(guests=None, note=None) == []


def test_длина_текста():
    assert проверить(note="я") == ["note"]
    assert проверить(note="очень длинная строка") == ["note"]
