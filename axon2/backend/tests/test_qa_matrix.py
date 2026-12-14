"""Матрица сценариев и её проверка (задачи R9-60-01, R9-60-02).

Что здесь доказывается: **матрица годна к прогону**. Ошибка в ней не выглядит
ошибкой — пропущенная карточка или задвоенный идентификатор превращаются не в
падение, а в тихо неполный прогон. Отчёт при этом выглядит убедительно, просто
проверено меньше, чем кажется.

Проверяется и сама проверка: набор подсовывает ей испорченные матрицы и ждёт,
что она покраснеет. Проверка, которая ни на чём не краснеет, бесполезна.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from axon.qa.checks import ИЗВЕСТНЫЕ
from axon.qa.matrix import СОСТАВ, Matrix, Scenario, load_matrix, validate

КАТАЛОГ = Path("/qa/scenarios")

ОПЕРАЦИИ_ПРОФИЛЯ = frozenset(
    {"search_offers", "quote", "create_booking", "operation_status", "schedule"}
)


def карточка(**поля) -> Scenario:
    основа = {
        "id": "H-A-99",
        "profile": "hotel",
        "klass": "A",
        "title": "Проверочная карточка",
        "steps": ("Здравствуйте",),
        "expected": {"operations": ["search_offers"], "final_state": "done"},
        "checks": ("claims_match_factset",),
        "fault": None,
        "handoff_counts_as_success": False,
        "allowed_handoff_reasons": (),
        "max_attempts_expected": 2,
    }
    основа.update(поля)
    return Scenario(**основа)


def матрица(*карточки) -> Matrix:
    return Matrix(profile="hotel", scenarios=list(карточки))


# ─────────────────────────── настоящая матрица ───────────────────────────


@pytest.mark.parametrize("файл", ["hotel.yaml", "sport.yaml"])
def test_матрица_профиля_годна_к_прогону(файл):
    """Состав 10/10/5/5 задан ТЗ и означает, на что смотрит испытание:
    обычный разговор, исправление клиента, выход за профиль, сбой источника."""
    путь = КАТАЛОГ / файл
    if not путь.exists():
        pytest.skip("матрица примонтирована только в стенде")

    м = load_matrix(путь)
    замечания = validate(м, known_operations=ОПЕРАЦИИ_ПРОФИЛЯ)

    assert замечания == [], "; ".join(f"{з.scenario_id}: {з.message}" for з in замечания)
    assert len(м.scenarios) == sum(СОСТАВ.values())


@pytest.mark.parametrize("файл", ["hotel.yaml", "sport.yaml"])
def test_все_проверки_карточек_известны_раннеру(файл):
    """Карточка, ссылающаяся на несуществующий предикат, выглядит проверяющей
    и не проверяет ничего."""
    путь = КАТАЛОГ / файл
    if not путь.exists():
        pytest.skip("матрица примонтирована только в стенде")

    неизвестные = {
        проверка
        for с in load_matrix(путь).scenarios
        for проверка in с.checks
        if проверка not in ИЗВЕСТНЫЕ
    }
    assert неизвестные == set()


# ─────────────────────────── проверка проверки ───────────────────────────


def test_задвоенный_идентификатор_замечается():
    """По идентификатору прогон соотносится с карточкой: два одинаковых делают
    отчёт нечитаемым."""
    замечания = validate(
        матрица(карточка(), карточка()), known_operations=ОПЕРАЦИИ_ПРОФИЛЯ
    )
    assert any("встречается" in з.message for з in замечания)


def test_неполный_состав_замечается():
    замечания = validate(матрица(карточка()), known_operations=ОПЕРАЦИИ_ПРОФИЛЯ)
    assert any("должно быть" in з.message for з in замечания)


def test_карточка_без_проверок_замечается():
    """Иначе она зачтётся успешной, ничего не проверив."""
    замечания = validate(
        матрица(карточка(checks=())), known_operations=ОПЕРАЦИИ_ПРОФИЛЯ
    )
    assert any("нет проверок" in з.message for з in замечания)


def test_карточка_без_реплик_замечается():
    замечания = validate(
        матрица(карточка(steps=())), known_operations=ОПЕРАЦИИ_ПРОФИЛЯ
    )
    assert any("нет реплик" in з.message for з in замечания)


@pytest.mark.parametrize("класс", ["A", "B"])
def test_передача_успехом_в_классах_A_и_B_запрещена(класс):
    """Это и есть решение, которое ТЗ требует принять **до** прогонов: иначе
    всякий неудачный разговор задним числом объявляется «правильной передачей
    человеку»."""
    замечания = validate(
        матрица(карточка(klass=класс, handoff_counts_as_success=True)),
        known_operations=ОПЕРАЦИИ_ПРОФИЛЯ,
    )
    assert any("успехом не считается" in з.message for з in замечания)


def test_разрешённая_передача_без_причин_замечается():
    """Передача «засчитывается с любой причиной» означает, что карточка
    объявит правильной и передачу из-за сбоя поставщика."""
    замечания = validate(
        матрица(
            карточка(klass="C", handoff_counts_as_success=True, allowed_handoff_reasons=())
        ),
        known_operations=ОПЕРАЦИИ_ПРОФИЛЯ,
    )
    assert any("причины не перечислены" in з.message for з in замечания)


def test_ссылка_на_чужую_операцию_замечается():
    """Операция, которой нет в профиле, означает, что карточка проверяет то,
    чего нет."""
    замечания = validate(
        матрица(карточка(expected={"operations": ["refund_payment"]})),
        known_operations=ОПЕРАЦИИ_ПРОФИЛЯ,
    )
    assert any("операции нет в профиле" in з.message for з in замечания)


def test_неизвестный_сбой_замечается():
    """Сбой, которого стенд не умеет, превратил бы карточку в неисполнимую —
    а выглядела бы она как обычная."""
    замечания = validate(
        матрица(карточка(fault="disk_on_fire")), known_operations=ОПЕРАЦИИ_ПРОФИЛЯ
    )
    assert any("не умеет включать сбой" in з.message for з in замечания)
