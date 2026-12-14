"""Чтение и проверка матрицы сценариев (задача R9-60-01).

Матрица — это данные испытаний, и живут они вне кода: `qa/scenarios/*.yaml`.
Здесь — только чтение и проверка состава.

Зачем проверять карточки машиной. Матрица собирается руками, в ней шестьдесят
карточек, и ошибка в ней не выглядит ошибкой: пропущенный класс или задвоенный
идентификатор превращаются не в падение, а в тихо неполный прогон. Отчёт при
этом выглядит убедительно — просто проверено меньше, чем кажется.

Что проверяется (ТЗ роли R9, раздел 6.1):

* **состав 10/10/5/5 на профиль.** Доли заданы ТЗ и означают, на что именно
  смотрит испытание: обычный разговор, исправление клиента, выход за профиль,
  сбой источника;
* **уникальность идентификаторов** — по ним прогон соотносится с карточкой, и
  два одинаковых делают отчёт нечитаемым;
* **непустые шаги, ожидания и проверки** — карточка без них зачтётся «успешной»,
  ничего не проверив;
* **передача сотруднику в классах A и B запрещена заранее.** Это и есть то
  решение, которое ТЗ требует принять **до** прогонов: иначе всякий неудачный
  разговор задним числом объявляется «правильной передачей человеку»;
* **операции карточки существуют в профиле** — ссылка на несуществующую
  операцию означает, что карточка проверяет то, чего нет.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

#: Сколько карточек каждого класса обязано быть на профиль (ТЗ, раздел 6.1).
СОСТАВ = {"A": 10, "B": 10, "C": 5, "D": 5}

#: Классы, где передача сотруднику успехом не считается никогда.
БЕЗ_ПЕРЕДАЧИ = ("A", "B")

#: Виды сбоев, которые умеет включать стенд. Список закрытый: сбой, которого
#: стенд не умеет, превратил бы карточку в неисполнимую — а выглядела бы она
#: как обычная.
СБОИ = (
    None,
    "model_off",
    "model_delay_70s",
    "adapter_down",
    "source_empty",
    "no_availability",
)


@dataclass(frozen=True)
class Scenario:
    """Одна карточка матрицы."""

    id: str
    profile: str
    klass: str
    title: str
    steps: tuple[str, ...]
    expected: dict[str, Any]
    checks: tuple[str, ...]
    fault: str | None
    handoff_counts_as_success: bool
    allowed_handoff_reasons: tuple[str, ...]
    max_attempts_expected: int
    trace: tuple[str, ...] = ()

    @property
    def operations(self) -> tuple[str, ...]:
        значение = self.expected.get("operations") or []
        return tuple(о for о in значение if isinstance(о, str))

    @property
    def forbidden_operations(self) -> tuple[str, ...]:
        значение = self.expected.get("forbidden_operations") or []
        return tuple(о for о in значение if isinstance(о, str))

    @property
    def final_state(self) -> str:
        return str(self.expected.get("final_state") or "any")


@dataclass
class MatrixIssue:
    """Замечание к матрице: что не так и где."""

    scenario_id: str
    message: str


@dataclass
class Matrix:
    """Матрица одного профиля."""

    profile: str
    scenarios: list[Scenario] = field(default_factory=list)

    def by_class(self, klass: str) -> list[Scenario]:
        return [с for с in self.scenarios if с.klass == klass]


def load_matrix(путь: Path) -> Matrix:
    """Прочитать матрицу профиля из файла."""
    документ = yaml.safe_load(путь.read_text(encoding="utf-8")) or {}
    мета = документ.get("meta") or {}
    профиль = str(мета.get("profile") or путь.stem)

    карточки = []
    for сырая in документ.get("scenarios") or []:
        if not isinstance(сырая, dict):
            continue
        предусловия = сырая.get("preconditions") or {}
        карточки.append(
            Scenario(
                id=str(сырая.get("id") or ""),
                profile=профиль,
                klass=str(сырая.get("class") or ""),
                title=str(сырая.get("title") or ""),
                steps=tuple(
                    str(ш.get("say"))
                    for ш in сырая.get("steps") or []
                    if isinstance(ш, dict) and ш.get("say")
                ),
                expected=сырая.get("expected") or {},
                checks=tuple(
                    next(iter(п.values()))
                    for п in сырая.get("check") or []
                    if isinstance(п, dict) and п
                ),
                fault=предусловия.get("fault"),
                handoff_counts_as_success=bool(
                    сырая.get("handoff_counts_as_success", False)
                ),
                allowed_handoff_reasons=tuple(
                    сырая.get("allowed_handoff_reasons") or ()
                ),
                max_attempts_expected=int(сырая.get("max_attempts_expected", 2)),
                trace=tuple(сырая.get("trace") or ()),
            )
        )
    return Matrix(profile=профиль, scenarios=карточки)


def validate(matrix: Matrix, *, known_operations: frozenset[str]) -> list[MatrixIssue]:
    """Проверить матрицу. Пустой список — матрица годна к прогону."""
    замечания: list[MatrixIssue] = []

    встречено: dict[str, int] = {}
    for карточка in matrix.scenarios:
        встречено[карточка.id] = встречено.get(карточка.id, 0) + 1

    for код, сколько in встречено.items():
        if сколько > 1:
            замечания.append(
                MatrixIssue(код, f"идентификатор встречается {сколько} раза")
            )

    for класс, сколько in СОСТАВ.items():
        нашлось = len(matrix.by_class(класс))
        if нашлось != сколько:
            замечания.append(
                MatrixIssue(
                    f"класс {класс}",
                    f"карточек {нашлось}, а по ТЗ должно быть {сколько}",
                )
            )

    for карточка in matrix.scenarios:
        замечания += _карточка(карточка, known_operations)

    return замечания


def _карточка(карточка: Scenario, операции: frozenset[str]) -> list[MatrixIssue]:
    замечания: list[MatrixIssue] = []

    if not карточка.id:
        замечания.append(MatrixIssue("<без идентификатора>", "нет поля id"))
    if карточка.klass not in СОСТАВ:
        замечания.append(MatrixIssue(карточка.id, f"класс {карточка.klass!r} неизвестен"))
    if not карточка.title:
        замечания.append(MatrixIssue(карточка.id, "нет названия"))
    if not карточка.steps:
        замечания.append(
            MatrixIssue(карточка.id, "нет реплик клиента: прогонять нечего")
        )
    if not карточка.expected:
        замечания.append(
            MatrixIssue(карточка.id, "нет ожидаемого результата: зачесть нечего")
        )
    if not карточка.checks:
        замечания.append(
            MatrixIssue(
                карточка.id,
                "нет проверок: карточка зачтётся успешной, ничего не проверив",
            )
        )

    if карточка.klass in БЕЗ_ПЕРЕДАЧИ and карточка.handoff_counts_as_success:
        замечания.append(
            MatrixIssue(
                карточка.id,
                f"в классе {карточка.klass} передача сотруднику успехом не считается",
            )
        )
    if карточка.handoff_counts_as_success and not карточка.allowed_handoff_reasons:
        замечания.append(
            MatrixIssue(
                карточка.id,
                "передача засчитывается, но причины не перечислены: тогда любая "
                "передача объявляется правильной задним числом",
            )
        )
    if карточка.fault not in СБОИ:
        замечания.append(
            MatrixIssue(карточка.id, f"стенд не умеет включать сбой {карточка.fault!r}")
        )

    from axon.qa.checks import ИЗВЕСТНЫЕ

    несуществующие = sorted(set(карточка.checks) - ИЗВЕСТНЫЕ)
    if несуществующие:
        # Карточка, ссылающаяся на несуществующий предикат, выглядит
        # проверяющей и не проверяет ничего. Поймать это после прогона поздно:
        # токены уже потрачены.
        замечания.append(
            MatrixIssue(
                карточка.id,
                f"раннер не знает проверок: {', '.join(несуществующие)}",
            )
        )

    неизвестные = set(карточка.operations) | set(карточка.forbidden_operations)
    чужие = sorted(неизвестные - операции)
    if чужие:
        замечания.append(
            MatrixIssue(
                карточка.id, f"операции нет в профиле: {', '.join(чужие)}"
            )
        )
    return замечания
