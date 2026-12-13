"""Схема профиля и её валидатор (К-1, задачи R3-30-02 и R3-30-03).

Проверяется три разных свойства, и путать их нельзя:

* **схема не дрейфует** — файл в репозитории совпадает с тем, что собирает код;
* **правильный документ проходит**, в том числе на 50 полях всех шести типов;
* **неправильный документ не проходит, и сказано где** — путь вида
  `fields[3].constraints.min`, по которому интерфейс подсвечивает поле.

Отдельно проверяется то, чего схема по своей природе не умеет: образец для поля
типа `text` применяется к тексту клиента, то есть к недоверенному вводу, и
образец с экспоненциальным разбором превращает одно сообщение в остановку
обработчика.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from axon.core.profile import limits, schema_builder
from axon.profiles.management.commands.build_profile_schema import schema_path
from axon.core.profile.validator import (
    CODE_LIMIT,
    CODE_VALIDATION,
    check_pattern,
    format_path,
    validate_profile,
)


# ─────────────────────────── образцы документов ───────────────────────────


def минимальный() -> dict[str, Any]:
    """Самый короткий профиль, который обязан проходить проверку."""
    return {
        "schema_version": "1.0",
        "meta": {
            "name": "Гостиница «Пример»",
            "locale": "ru-RU",
            "currency": "KGS",
            "timezone": "Asia/Bishkek",
            "money_scale": 2,
        },
        "company": {"legal_name": "ОсОО «Пример»"},
        "fields": [
            {
                "code": "check_in",
                "title": "Дата заезда",
                "type": "date",
                "required": True,
                "constraints": {"min": "today"},
                "stage": "collect",
                "pii": False,
            }
        ],
        "scenario": {
            "initial_stage": "greet",
            "stages": [
                {"code": "greet", "title": "Приветствие", "operations": []},
                {"code": "collect", "title": "Сбор данных", "operations": []},
            ],
            "transitions": [
                {
                    "from": "greet",
                    "to": "collect",
                    "when": {"always": True},
                }
            ],
        },
        "operations": ["search_offers"],
        "adapter": {"name": "hotel", "version": "1.0"},
    }


def поле(код: str, тип: str) -> dict[str, Any]:
    """Поле указанного типа с ограничениями, осмысленными именно для него."""
    ограничения: dict[str, Any] = {
        "text": {"min_len": 1, "max_len": 200},
        "number": {"min": 1, "max": 99, "scale": 2},
        "date": {"min": "today"},
        "datetime": {"min": "2026-01-01T00:00:00+06:00"},
        "boolean": {},
        "enum": {"options": [{"code": "a", "title": "А"}], "multiple": False},
    }[тип]
    return {
        "code": код,
        "title": f"Поле {код}",
        "type": тип,
        "required": False,
        "constraints": ограничения,
        "stage": "collect",
    }


def с_полями(сколько: int) -> dict[str, Any]:
    """Профиль с указанным числом полей, по кругу всех шести типов."""
    документ = минимальный()
    документ["fields"] = [
        поле(f"f{номер}", schema_builder.FIELD_TYPES[номер % len(schema_builder.FIELD_TYPES)])
        for номер in range(сколько)
    ]
    return документ


# ─────────────────────────── дрейф схемы ───────────────────────────


def test_файл_схемы_совпадает_с_тем_что_собирает_код():
    """Файл отдаётся фронтенду для построения форм, второй копии схемы нет (К-1).

    Если его поправить руками, правка потеряется при следующей сборке — и
    фронтенд начнёт строить формы не по той схеме, по которой сервер проверяет.
    """
    путь = schema_path()
    assert путь.exists(), f"нет файла схемы: {путь}. Соберите: manage.py build_profile_schema"
    assert путь.read_text(encoding="utf-8") == schema_builder.dump(), (
        "файл схемы разошёлся со сборщиком. Перегенерируйте: "
        "manage.py build_profile_schema"
    )


def test_сборка_схемы_повторяема():
    assert schema_builder.dump() == schema_builder.dump()


def test_в_схеме_ровно_шесть_типов_полей():
    """К-1.1: ровно шесть типов, расширение — только новым ADR."""
    схема = schema_builder.build()
    типы = схема["$defs"]["field"]["properties"]["type"]["enum"]
    assert len(типы) == 6
    assert set(типы) == set(schema_builder.FIELD_TYPES)


def test_условия_развёрнуты_на_три_уровня_а_не_рекурсивны():
    """К-1.2: глубину ограничивает структура схемы, а не обход дерева в коде.

    Обход можно забыть вызвать, схему забыть нельзя.
    """
    схема = schema_builder.build()
    уровни = [k for k in схема["$defs"] if k.startswith("condition_depth_")]
    assert sorted(уровни) == [
        f"condition_depth_{н}" for н in range(limits.MAX_CONDITION_DEPTH + 1)
    ]
    # Нулевой уровень — только предикаты, без комбинаторов: иначе глубина
    # ограничена не была бы.
    нулевой = json.dumps(схема["$defs"]["condition_depth_0"], ensure_ascii=False)
    assert "all_of" not in нулевой and "any_of" not in нулевой


# ─────────────────────────── правильные документы ───────────────────────────


def test_минимальный_профиль_проходит():
    отчёт = validate_profile(минимальный())
    assert отчёт.ok, [str(н) for н in отчёт.violations]


def test_профиль_на_пятьдесят_полей_всех_типов_проходит():
    """Требование ТЗ 3.1.4 и половина критерия 60.1 (вторая — публикация)."""
    отчёт = validate_profile(с_полями(limits.MIN_FIELDS_SUPPORTED))
    assert отчёт.ok, [str(н) for н in отчёт.violations][:5]


@pytest.mark.parametrize(
    "условие",
    [
        {"always": True},
        {"field_filled": "check_in"},
        {"all_of": [{"field_filled": "check_in"}, {"always": True}]},
        {
            "all_of": [
                {"field_filled": "check_in"},
                {"any_of": [{"always": True}, {"field_equals": {"field": "x", "value": 1}}]},
            ]
        },
        {
            "all_of": [
                {"field_filled": "check_in"},
                {
                    "any_of": [
                        {"always": True},
                        {"not": {"field_in": {"field": "x", "values": [1, 2]}}},
                    ]
                },
            ]
        },
    ],
    ids=["глубина0_always", "глубина0_filled", "глубина1", "глубина2", "глубина3"],
)
def test_условия_до_третьей_глубины_проходят(условие):
    документ = минимальный()
    документ["scenario"]["transitions"][0]["when"] = условие
    отчёт = validate_profile(документ)
    assert отчёт.ok, [str(н) for н in отчёт.violations]


# ─────────────────────────── неправильные документы ───────────────────────────


НЕГОДНЫЕ: dict[str, tuple[Any, str, str]] = {}


def _негодный(имя: str, правка, путь: str, код: str = CODE_VALIDATION):
    НЕГОДНЫЕ[имя] = (правка, путь, код)


_негодный("text_чужое_ограничение", lambda д: д["fields"][0].update(
    {"type": "text", "constraints": {"scale": 2}}), "fields[0].constraints")
_негодный("text_негодный_min_len", lambda д: д["fields"][0].update(
    {"type": "text", "constraints": {"min_len": -1}}), "fields[0].constraints.min_len")
_негодный("number_чужое_ограничение", lambda д: д["fields"][0].update(
    {"type": "number", "constraints": {"pattern": "^a$"}}), "fields[0].constraints")
_негодный("number_шкала_за_пределом", lambda д: д["fields"][0].update(
    {"type": "number", "constraints": {"scale": 9}}), "fields[0].constraints.scale", CODE_LIMIT)
_негодный("date_негодный_литерал", lambda д: д["fields"][0].update(
    {"type": "date", "constraints": {"min": "завтра"}}), "fields[0].constraints.min")
_негодный("date_чужое_ограничение", lambda д: д["fields"][0].update(
    {"type": "date", "constraints": {"max_len": 5}}), "fields[0].constraints")
_негодный("datetime_не_дата", lambda д: д["fields"][0].update(
    {"type": "datetime", "constraints": {"min": 5}}), "fields[0].constraints.min")
_негодный("datetime_чужое_ограничение", lambda д: д["fields"][0].update(
    {"type": "datetime", "constraints": {"options": []}}), "fields[0].constraints")
_негодный("boolean_с_ограничением", lambda д: д["fields"][0].update(
    {"type": "boolean", "constraints": {"min": 1}}), "fields[0].constraints")
_негодный("enum_без_вариантов", lambda д: д["fields"][0].update(
    {"type": "enum", "constraints": {"options": []}}), "fields[0].constraints.options")
_негодный("enum_вариант_без_заголовка", lambda д: д["fields"][0].update(
    {"type": "enum", "constraints": {"options": [{"code": "a"}]}}),
    "fields[0].constraints.options[0]")
_негодный("седьмой_тип", lambda д: д["fields"][0].update({"type": "money"}),
          "fields[0].type")
_негодный("код_поля_с_пробелом", lambda д: д["fields"][0].update({"code": "check in"}),
          "fields[0].code")
_негодный("полей_больше_предела",
          lambda д: д.update({"fields": [поле(f"f{i}", "text") for i in range(limits.MAX_FIELDS + 1)]}),
          "fields", CODE_LIMIT)
_негодный("описание_длиннее_предела",
          lambda д: д["company"].update({"description": "я" * (limits.MAX_COMPANY_DESCRIPTION_CHARS + 1)}),
          "company.description", CODE_LIMIT)
_негодный("нет_обязательного_раздела", lambda д: д.pop("adapter"), "")
_негодный("лишний_раздел_верхнего_уровня", lambda д: д.update({"секрет": 1}), "")
_негодный("условие_четвёртой_глубины", lambda д: д["scenario"]["transitions"][0].update(
    {"when": {"all_of": [{"any_of": [{"not": {"all_of": [{"always": True}]}}]}]}}),
    "scenario.transitions[0].when")
_негодный("отрицание_со_списком", lambda д: д["scenario"]["transitions"][0].update(
    {"when": {"not": [{"always": True}]}}), "scenario.transitions[0].when")
_негодный("валюта_строчными", lambda д: д["meta"].update({"currency": "kgs"}), "meta.currency")


@pytest.mark.parametrize("имя", sorted(НЕГОДНЫЕ))
def test_негодный_документ_отклоняется_с_указанием_места(имя):
    правка, ожидаемый_путь, ожидаемый_код = НЕГОДНЫЕ[имя]
    документ = минимальный()
    правка(документ)

    отчёт = validate_profile(документ)

    assert not отчёт.ok, f"{имя}: документ прошёл проверку, хотя не должен"
    пути = {н.path for н in отчёт.violations}
    assert ожидаемый_путь in пути, (
        f"{имя}: ожидался путь {ожидаемый_путь!r}, получены {sorted(пути)}"
    )
    коды = {н.code for н in отчёт.violations if н.path == ожидаемый_путь}
    assert ожидаемый_код in коды, f"{имя}: коды по этому пути {коды}"


def test_пустой_объект_отклоняется():
    отчёт = validate_profile({})
    assert not отчёт.ok
    # Пустой документ — это не одна ошибка, а отсутствие всех обязательных
    # разделов: сообщить надо про каждый, иначе исправлять придётся по одному.
    assert len(отчёт.violations) >= 5


def test_не_объект_отклоняется():
    for значение in ([], "строка", 5, None):
        assert not validate_profile(значение).ok


# ─────────────────────────── безопасность образцов ───────────────────────────


@pytest.mark.parametrize(
    "образец",
    ["(a+)+$", "(a*)*b", r"(\d+)+", "(?=secret)", "(?!x)a", "(?<=a)b", r"(a)\1"],
)
def test_опасный_образец_отклоняется(образец):
    """Образец применяется к тексту клиента — к недоверенному вводу (АИ-12)."""
    assert check_pattern(образец) is not None, f"образец {образец!r} принят"


@pytest.mark.parametrize("образец", ["^[0-9]{4}$", "^[a-z_]+$", r"^\+996[0-9]{9}$"])
def test_безопасный_образец_принимается(образец):
    assert check_pattern(образец) is None


def test_опасный_образец_в_профиле_даёт_путь_до_поля():
    документ = минимальный()
    документ["fields"][0] = {
        **поле("note", "text"),
        "constraints": {"pattern": "(a+)+$"},
    }
    отчёт = validate_profile(документ)
    пути = {н.path for н in отчёт.violations}
    assert "fields[0].constraints.pattern" in пути, sorted(пути)


def test_несобираемый_образец_отклоняется():
    assert check_pattern("([a-z") is not None


# ─────────────────────────── формат пути ───────────────────────────


@pytest.mark.parametrize(
    "части,ожидается",
    [
        ([], ""),
        (["meta"], "meta"),
        (["meta", "currency"], "meta.currency"),
        (["fields", 3, "constraints", "min"], "fields[3].constraints.min"),
        (["scenario", "transitions", 0, "when"], "scenario.transitions[0].when"),
    ],
)
def test_путь_ошибки_читается_человеком(части, ожидается):
    assert format_path(части) == ожидается
