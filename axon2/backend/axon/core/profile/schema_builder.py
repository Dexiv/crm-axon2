"""Построитель JSON Schema профиля бизнеса (К-1, задача R3-30-02).

Схема строится кодом, а не пишется руками, по трём причинам.

1. **Пределы берутся из одного места.** Числа живут в `limits.py`, и схема
   получает их оттуда же, откуда валидатор берёт их для сообщений об ошибке.
   Схема, написанная руками, расходится с кодом на первой же правке предела, и
   расходится тихо: документ проходит проверку схемой и падает дальше.
2. **Условия переходов развёрнуты на три уровня, а не описаны рекурсивно.**
   Глубину ограничивает сама структура (К-1.2), поэтому четвёртый уровень
   отвергается до интерпретации. Писать четыре почти одинаковых уровня руками —
   это гарантированно разойтись в одном из них.
3. **Файл схемы один на всех.** Он отдаётся фронтенду для построения форм, и
   второй, «фронтовой», копии не существует (К-1). Значит он должен
   перегенерироваться байт в байт, иначе в сборке будет вечный шум от различий.

Собранный файл лежит в `schema/profile.v1_0.schema.json`. Тест дрейфа
перегенерирует его и сверяет с тем, что в репозитории: если кто-то поправит
схему руками, тест это покажет.
"""

from __future__ import annotations

import json
from typing import Any

from axon.core.profile import limits

SCHEMA_VERSION = "1.0"
SCHEMA_ID = "https://axon2.local/schema/profile.v1_0.schema.json"

# Шесть типов полей и ничего больше. Расширение — только новым ADR (К-1.1,
# ТЗ 3.1.4). Список здесь единственный: валидатор берёт его отсюда же.
FIELD_TYPES = ("text", "number", "date", "datetime", "boolean", "enum")

CONTACT_KINDS = ("phone", "email", "telegram", "whatsapp", "other")

# Группы правил проверки ответа (К-6).
VERIFICATION_GROUPS = ("G1", "G2", "G3", "G4", "G5")

_CODE = {
    "type": "string",
    # Код — машинное имя: оно попадает в условия переходов, в ключи значений
    # заявки и в запрос к модели. Пробелы и регистр в таком имени создают пары
    # «почти одинаковых» кодов, которые человек не различит глазами.
    "pattern": "^[a-z][a-z0-9_]*$",
    "maxLength": limits.MAX_CODE_LEN,
}

_TITLE = {"type": "string", "minLength": 1, "maxLength": limits.MAX_TITLE_LEN}

# Значение для сравнения в условии: скаляр. Объекты и списки запрещены —
# сравнивать структуры интерпретатор не умеет и уметь не должен (АИ-4).
_SCALAR = {"type": ["string", "number", "boolean"]}


# ─────────────────────────── условия переходов ───────────────────────────


def _predicates() -> dict[str, Any]:
    """Шесть предикатов К-1.2. Ровно один ключ в объекте."""
    варианты = [
        {
            "type": "object",
            "required": ["all_required_filled"],
            "additionalProperties": False,
            "properties": {
                "all_required_filled": {
                    "type": "array",
                    "items": _CODE,
                    "minItems": 1,
                    "maxItems": limits.MAX_CONDITION_ITEMS,
                }
            },
        },
        {
            "type": "object",
            "required": ["field_equals"],
            "additionalProperties": False,
            "properties": {
                "field_equals": {
                    "type": "object",
                    "required": ["field", "value"],
                    "additionalProperties": False,
                    "properties": {"field": _CODE, "value": _SCALAR},
                }
            },
        },
        {
            "type": "object",
            "required": ["field_in"],
            "additionalProperties": False,
            "properties": {
                "field_in": {
                    "type": "object",
                    "required": ["field", "values"],
                    "additionalProperties": False,
                    "properties": {
                        "field": _CODE,
                        "values": {
                            "type": "array",
                            "items": _SCALAR,
                            "minItems": 1,
                            "maxItems": limits.MAX_CONDITION_ITEMS,
                        },
                    },
                }
            },
        },
        {
            "type": "object",
            "required": ["field_filled"],
            "additionalProperties": False,
            "properties": {"field_filled": _CODE},
        },
        {
            "type": "object",
            "required": ["operation_succeeded"],
            "additionalProperties": False,
            "properties": {"operation_succeeded": _CODE},
        },
        {
            "type": "object",
            "required": ["always"],
            "additionalProperties": False,
            # `true` и только `true`: «always: false» означало бы переход,
            # который никогда не случится, то есть мёртвую ветку сценария.
            "properties": {"always": {"const": True}},
        },
    ]
    return {"oneOf": варианты}


def _combinators(ниже: str) -> list[dict[str, Any]]:
    """Комбинаторы над условиями уровня `ниже`.

    `not` принимает ровно один узел: список внутри него запрещён (ADR-0020).
    Отрицание нескольких условий записывается как `{"not": {"any_of": [...]}}` —
    так видно, что именно отрицается, а не угадывается по длине списка.
    """
    массив = {
        "type": "array",
        "items": {"$ref": ниже},
        "minItems": 1,
        "maxItems": limits.MAX_CONDITION_ITEMS,
    }
    return [
        {
            "type": "object",
            "required": ["all_of"],
            "additionalProperties": False,
            "properties": {"all_of": массив},
        },
        {
            "type": "object",
            "required": ["any_of"],
            "additionalProperties": False,
            "properties": {"any_of": массив},
        },
        {
            "type": "object",
            "required": ["not"],
            "additionalProperties": False,
            "properties": {"not": {"$ref": ниже}},
        },
    ]


def _condition_definitions() -> dict[str, Any]:
    """Условия, развёрнутые по уровням глубины.

    Уровень 0 — одиночный предикат. Каждый следующий уровень добавляет
    комбинатор над предыдущим. Верхний уровень равен `MAX_CONDITION_DEPTH`,
    поэтому документ глубиной на единицу больше не проходит схему — и не
    доходит до интерпретатора вовсе.
    """
    определения: dict[str, Any] = {"condition_depth_0": _predicates()}
    for глубина in range(1, limits.MAX_CONDITION_DEPTH + 1):
        ниже = f"#/$defs/condition_depth_{глубина - 1}"
        определения[f"condition_depth_{глубина}"] = {
            "oneOf": [*_predicates()["oneOf"], *_combinators(ниже)]
        }
    return определения


# ─────────────────────────── поля заявки ───────────────────────────


def _field_constraints() -> list[dict[str, Any]]:
    """Разветвление допустимых ограничений по типу поля (К-1.1).

    Записано через `if/then`: ограничение, осмысленное для одного типа,
    бессмысленно для другого. Без разветвления `pattern` можно было бы задать
    числу, а `scale` — строке, и профиль прошёл бы проверку, оставив ошибку на
    потом.
    """

    def ветка(тип: str, свойства: dict[str, Any]) -> dict[str, Any]:
        return {
            "if": {"properties": {"type": {"const": тип}}, "required": ["type"]},
            "then": {
                "properties": {
                    "constraints": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": свойства,
                    }
                }
            },
        }

    # Форма проверяется образцом, а не ключевым словом `format`. Это не
    # придирка: по стандарту JSON Schema `format` — пометка, а не проверка, и
    # проверяльщики по умолчанию её не применяют. С `format: date` строка
    # «завтра» проходила бы как дата, и обнаружилось бы это уже на профиле
    # заказчика.
    #
    # Литерал `today` допускается наравне с датой (К-1.1): «не раньше сегодня» —
    # обычное ограничение, и записывать его фиксированной датой значило бы, что
    # профиль протухнет назавтра.
    _ДАТА = {
        "type": "string",
        "pattern": "^(today|[0-9]{4}-[0-9]{2}-[0-9]{2})$",
    }
    _ДАТА_СО_ВРЕМЕНЕМ = {
        "type": "string",
        "pattern": (
            "^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
            "([.][0-9]+)?(Z|[+-][0-9]{2}:[0-9]{2})$"
        ),
    }
    дата = {"min": _ДАТА, "max": _ДАТА}

    return [
        ветка(
            "text",
            {
                "min_len": {"type": "integer", "minimum": 0},
                "max_len": {"type": "integer", "minimum": 1},
                # Образец проверяется отдельно валидатором на безопасное
                # подмножество: схема не умеет отличить образец с
                # экспоненциальным разбором от безопасного.
                "pattern": {"type": "string", "maxLength": limits.MAX_TITLE_LEN},
            },
        ),
        ветка(
            "number",
            {
                "min": {"type": "number"},
                "max": {"type": "number"},
                "scale": {
                    "type": "integer",
                    "minimum": limits.MIN_MONEY_SCALE,
                    "maximum": limits.MAX_MONEY_SCALE,
                },
            },
        ),
        ветка("date", дата),
        ветка(
            "datetime",
            {"min": _ДАТА_СО_ВРЕМЕНЕМ, "max": _ДАТА_СО_ВРЕМЕНЕМ},
        ),
        # У логического типа ограничений нет вовсе: единственное, что можно про
        # него сказать, — обязателен он или нет, а это отдельное свойство.
        ветка("boolean", {}),
        ветка(
            "enum",
            {
                "options": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": limits.MAX_ENUM_OPTIONS,
                    "items": {
                        "type": "object",
                        "required": ["code", "title"],
                        "additionalProperties": False,
                        "properties": {"code": _CODE, "title": _TITLE},
                    },
                },
                "multiple": {"type": "boolean"},
            },
        ),
    ]


def _field() -> dict[str, Any]:
    return {
        "type": "object",
        "required": ["code", "title", "type", "required", "stage"],
        "additionalProperties": False,
        "properties": {
            "code": _CODE,
            "title": _TITLE,
            "type": {"enum": list(FIELD_TYPES)},
            # Обязательность логического поля означает «значение задано», а не
            # «значение истинно» (ADR-0020). Требование истинности выражается
            # условием перехода `field_equals`.
            "required": {"type": "boolean"},
            "constraints": {"type": "object"},
            "stage": _CODE,
            # Поля с пометкой персональных данных не выгружаются при экспорте
            # профиля (К-1.3).
            "pii": {"type": "boolean"},
        },
        "allOf": _field_constraints(),
    }


# ─────────────────────────── разделы профиля ───────────────────────────


def _meta() -> dict[str, Any]:
    return {
        "type": "object",
        "required": ["name", "locale", "currency", "timezone", "money_scale"],
        "additionalProperties": False,
        "properties": {
            "name": _TITLE,
            "locale": {"type": "string", "pattern": "^[a-z]{2}-[A-Z]{2}$"},
            # Код валюты по ISO 4217. Шкала задаётся отдельно: у валют она разная,
            # и выводить её из кода значило бы зашить справочник в приложение.
            "currency": {"type": "string", "pattern": "^[A-Z]{3}$"},
            "timezone": {"type": "string", "minLength": 1, "maxLength": 64},
            "money_scale": {
                "type": "integer",
                "minimum": limits.MIN_MONEY_SCALE,
                "maximum": limits.MAX_MONEY_SCALE,
            },
        },
    }


def _company() -> dict[str, Any]:
    return {
        "type": "object",
        "required": ["legal_name"],
        "additionalProperties": False,
        "properties": {
            "legal_name": _TITLE,
            "contacts": {
                "type": "array",
                "maxItems": limits.MAX_CONTACTS,
                "items": {
                    "type": "object",
                    "required": ["kind", "value"],
                    "additionalProperties": False,
                    "properties": {
                        "kind": {"enum": list(CONTACT_KINDS)},
                        "value": {"type": "string", "minLength": 1, "maxLength": 200},
                    },
                },
            },
            "working_hours": {
                "type": "array",
                "maxItems": limits.MAX_WORKING_HOURS,
                "items": {
                    "type": "object",
                    "required": ["weekday", "from", "to"],
                    "additionalProperties": False,
                    "properties": {
                        # 1 — понедельник, 7 — воскресенье (ISO 8601). Ноль не
                        # используется: в разных странах он означает разные дни.
                        "weekday": {"type": "integer", "minimum": 1, "maximum": 7},
                        "from": {"type": "string", "pattern": "^[0-2][0-9]:[0-5][0-9]$"},
                        "to": {"type": "string", "pattern": "^[0-2][0-9]:[0-5][0-9]$"},
                    },
                },
            },
            "description": {
                "type": "string",
                "maxLength": limits.MAX_COMPANY_DESCRIPTION_CHARS,
            },
        },
    }


def _services() -> dict[str, Any]:
    return {
        "type": "array",
        "maxItems": limits.MAX_SERVICES,
        "items": {
            "type": "object",
            "required": ["code", "title", "unit"],
            "additionalProperties": False,
            "properties": {
                "code": _CODE,
                "title": _TITLE,
                "unit": {"type": "string", "minLength": 1, "maxLength": 32},
                # Произвольные признаки услуги. Их читает предметный адаптер, а
                # ядро про них ничего не знает и знать не должно (АИ-1).
                "attrs": {"type": "object"},
            },
        },
    }


def _pricing() -> dict[str, Any]:
    return {
        "type": "object",
        "required": ["mode"],
        "additionalProperties": False,
        "properties": {
            # `adapter` — цену считает предметный адаптер; `list` — берётся из
            # запасного прайс-листа. Третьего способа нет: «считает ассистент»
            # означало бы доверить расчёт цены языковой модели.
            "mode": {"enum": ["adapter", "list"]},
            "fallback_price_list": {
                "type": "array",
                "maxItems": limits.MAX_PRICE_LIST,
                "items": {
                    "type": "object",
                    "required": ["service_code", "amount_minor", "currency"],
                    "additionalProperties": False,
                    "properties": {
                        "service_code": _CODE,
                        # Сумма целым числом в наименьших единицах (АИ-8).
                        # Дробное число здесь означало бы хранение денег
                        # в плавающей точке.
                        "amount_minor": {
                            "type": "integer",
                            "minimum": 0,
                            "maximum": limits.MAX_AMOUNT_MINOR,
                        },
                        "currency": {"type": "string", "pattern": "^[A-Z]{3}$"},
                    },
                },
            },
        },
    }


def _scenario() -> dict[str, Any]:
    верх = f"#/$defs/condition_depth_{limits.MAX_CONDITION_DEPTH}"
    return {
        "type": "object",
        "required": ["initial_stage", "stages", "transitions"],
        "additionalProperties": False,
        "properties": {
            "initial_stage": _CODE,
            "stages": {
                "type": "array",
                "minItems": 1,
                "maxItems": limits.MAX_STAGES,
                "items": {
                    "type": "object",
                    "required": ["code", "title"],
                    "additionalProperties": False,
                    "properties": {
                        "code": _CODE,
                        "title": _TITLE,
                        "operations": {
                            "type": "array",
                            "maxItems": limits.MAX_OPERATIONS,
                            "items": _CODE,
                        },
                    },
                },
            },
            "transitions": {
                "type": "array",
                "maxItems": limits.MAX_TRANSITIONS,
                "items": {
                    "type": "object",
                    "required": ["from", "to", "when"],
                    "additionalProperties": False,
                    "properties": {
                        "from": _CODE,
                        "to": _CODE,
                        "when": {"$ref": верх},
                    },
                },
            },
        },
    }


def build() -> dict[str, Any]:
    """Собрать документ схемы профиля версии 1.0."""
    return {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "$id": SCHEMA_ID,
        "title": "Профиль бизнеса AXON-2",
        "description": (
            "Схема документа профиля по контракту К-1. Собирается кодом из "
            "axon/core/profile/schema_builder.py; править руками нельзя — "
            "правка будет потеряна при следующей сборке и поймана тестом дрейфа."
        ),
        "type": "object",
        "required": [
            "schema_version",
            "meta",
            "company",
            "fields",
            "scenario",
            "operations",
            "adapter",
        ],
        "additionalProperties": False,
        "properties": {
            "schema_version": {"const": SCHEMA_VERSION},
            "meta": _meta(),
            "company": _company(),
            "services": _services(),
            "pricing": _pricing(),
            "fields": {
                "type": "array",
                "minItems": 1,
                "maxItems": limits.MAX_FIELDS,
                "items": {"$ref": "#/$defs/field"},
            },
            "scenario": _scenario(),
            "operations": {
                "type": "array",
                "maxItems": limits.MAX_OPERATIONS,
                "items": _CODE,
            },
            "adapter": {
                "type": "object",
                "required": ["name", "version"],
                "additionalProperties": False,
                "properties": {
                    "name": _CODE,
                    "version": {"type": "string", "pattern": "^[0-9]+\\.[0-9]+$"},
                    # Ссылка на секрет, а не сам секрет. При экспорте выгружается
                    # только она (К-1.3): значение остаётся на сервере.
                    "config_ref": {
                        "type": "string",
                        # Форма ссылки задана целиком, а не одной приставкой.
                        # Приставки мало: `secret://../../../etc/passwd`
                        # начинается правильно и остаётся путём (найдено
                        # набором CODE-06). Разрешены строчные буквы, цифры и
                        # знаки `_`, `-`, `.`, `/`; две точки подряд запрещены,
                        # поэтому выход вверх по дереву невозможен.
                        "pattern": r"^secret://(?!.*\.\.)[a-z0-9][a-z0-9_./-]*$",
                        "maxLength": 200,
                    },
                },
            },
            "verification": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "enabled_groups": {
                        "type": "array",
                        "items": {"enum": list(VERIFICATION_GROUPS)},
                        "uniqueItems": True,
                    },
                    "max_corrections": {"type": "integer", "minimum": 0, "maximum": 5},
                },
            },
            "assistant": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "max_message_chars": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": limits.MAX_MESSAGE_CHARS,
                    },
                    "style_hint": {"type": "string", "maxLength": 500},
                },
            },
        },
        "$defs": {"field": _field(), **_condition_definitions()},
    }


def dump() -> str:
    """Текст файла схемы.

    `sort_keys` и фиксированный отступ нужны для того, чтобы перегенерация
    давала байт в байт тот же файл: иначе каждая сборка показывала бы
    различия, и тест дрейфа стал бы шумом, который перестают читать.
    """
    return json.dumps(build(), ensure_ascii=False, indent=2, sort_keys=True) + "\n"


def file_name() -> str:
    """Имя файла выгрузки. Путь к нему ядро не знает и знать не должно.

    Файловая система ядру недоступна по инварианту АИ-4 — это проверяет линтер,
    и это не формальность: интерпретатор условий живёт в этом же пакете, и
    запрет на доступ к файлам для него обязателен. Куда класть файл, решает
    приложение (команда `build_profile_schema`).
    """
    return f"profile.v{SCHEMA_VERSION.replace('.', '_')}.schema.json"
