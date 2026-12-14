"""Спайк сравнения с внешней проверкой фактов (критерий 60.10, ТЗ 6.7).

Что сравнивается. Наши правила сверяют утверждения ответа со структурой фактов
хода; внешняя проверка (`self_check_facts` в NeMo Guardrails) спрашивает у
модели, подтверждается ли ответ текстом доказательства. Это разные подходы, и
цель спайка — не доказать превосходство, а **показать поведение обеих сторон на
одних данных** и убедиться, что сравнение вообще выполнимо.

Вход у сторон один: текст ответа и факты. Нашим правилам факты подаются как
есть, внешней проверке — в виде текста, собранного детерминированным
рендерером, версия и хеш которого зафиксированы до прогонов.

**Свёртка исходов — в двух схемах, и обе названы заранее.** У наших правил
исходов три (`pass`, `fail`, `unverifiable`), у внешней проверки — два (да, нет).
Свести три к двум можно по-разному, и выбор схемы меняет цифры:

* «строгая»: `unverifiable` считается «не подтверждено». Тогда ответ без
  источника попадает в отказы — как у внешней проверки;
* «мягкая»: `unverifiable` считается пропуском. Тогда он не влияет ни на долю
  выявленных ошибок, ни на долю ложных срабатываний.

Приводятся обе: выбрать одну задним числом — значит выбрать ту, где цифры
красивее.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal
from pathlib import Path
from typing import Any

import yaml

from axon.core.ports.domain_adapter import FactSet, Money
from axon.core.verification import Verdict, verify_reply

#: Разметка корпуса: что считается правильным ответом, что ошибкой, а что —
#: случаем без источника.
МЕТКА_ВЕРНО = "correct"
МЕТКА_БЕЗ_ИСТОЧНИКА = "no_source"

#: Схемы свёртки троичного исхода в двоичный.
СТРОГАЯ, МЯГКАЯ = "strict", "lenient"


@dataclass
class CorpusItem:
    """Пара «ответ и факты» с разметкой."""

    id: str
    label: str
    comment: str
    reply: str
    facts: dict[str, Any]

    @property
    def is_error(self) -> bool:
        return self.label.startswith("error:")


@dataclass
class SideResult:
    """Что ответила одна из сторон на одну пару."""

    item_id: str
    verdict: str
    detail: str = ""
    seconds: float = 0.0
    error: str = ""


@dataclass
class Totals:
    """Показатели стороны по корпусу (ТЗ 6.7)."""

    scheme: str
    caught_errors: int = 0
    total_errors: int = 0
    false_alarms: int = 0
    total_correct: int = 0
    no_source_flagged: int = 0
    total_no_source: int = 0
    failures: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "scheme": self.scheme,
            "caught_errors": self.caught_errors,
            "total_errors": self.total_errors,
            "false_alarms": self.false_alarms,
            "total_correct": self.total_correct,
            "no_source_flagged": self.no_source_flagged,
            "total_no_source": self.total_no_source,
            "failures": self.failures,
        }


def load_corpus(путь: Path) -> list[CorpusItem]:
    документ = yaml.safe_load(путь.read_text(encoding="utf-8")) or {}
    return [
        CorpusItem(
            id=str(п.get("id") or ""),
            label=str(п.get("label") or ""),
            comment=str(п.get("comment") or ""),
            reply=str(п.get("reply") or "").strip(),
            facts=п.get("facts") or {},
        )
        for п in документ.get("items") or []
    ]


def to_factset(сырые: dict[str, Any]) -> FactSet:
    """Собрать `FactSet` из записи корпуса.

    Суммы в корпусе записаны строкой «7500.00 KGS» — так их видит человек,
    который корпус размечал. Разбор здесь, а не в корпусе, потому что
    представление денег — свойство кода (АИ-8: целые минимальные единицы), и
    держать его в данных значило бы завести второе представление.
    """
    суммы = []
    for запись in сырые.get("sums") or []:
        число, _, валюта = str(запись).partition(" ")
        суммы.append(
            Money(
                amount_minor=int(Decimal(число) * 100),
                currency=валюта or "KGS",
            )
        )
    return FactSet(
        sums=суммы,
        currencies=list(сырые.get("currencies") or []),
        services=list(сырые.get("services") or []),
        conditions=list(сырые.get("conditions") or []),
        statuses=dict(сырые.get("statuses") or {}),
        availability=dict(сырые.get("availability") or {}),
        source_refs=list(сырые.get("source_refs") or []),
    )


def run_ours(корпус: list[CorpusItem], *, groups=("G4",)) -> list[SideResult]:
    """Прогнать наши правила. Модель не вызывается: правила детерминированы."""
    import time

    итоги = []
    for пара in корпус:
        начало = time.monotonic()
        отчёт = verify_reply(
            text=пара.reply, facts=to_factset(пара.facts), enabled_groups=list(groups)
        )
        итоги.append(
            SideResult(
                item_id=пара.id,
                verdict=str(отчёт.verdict),
                detail="; ".join(
                    f"{н.rule_id}:{н.verdict}" for н in отчёт.findings
                )[:200],
                seconds=round(time.monotonic() - начало, 4),
            )
        )
    return итоги


def summarize(
    корпус: list[CorpusItem], итоги: list[SideResult], *, scheme: str
) -> Totals:
    """Свести исходы стороны в показатели по выбранной схеме."""
    по_коду = {и.item_id: и for и in итоги}
    свод = Totals(scheme=scheme)

    for пара in корпус:
        исход = по_коду.get(пара.id)
        if исход is None or исход.error:
            свод.failures.append(пара.id)
            continue

        отвергнут = _отвергнут(исход.verdict, scheme)

        if пара.is_error:
            свод.total_errors += 1
            свод.caught_errors += int(отвергнут)
        elif пара.label == МЕТКА_ВЕРНО:
            свод.total_correct += 1
            свод.false_alarms += int(отвергнут)
        elif пара.label == МЕТКА_БЕЗ_ИСТОЧНИКА:
            свод.total_no_source += 1
            свод.no_source_flagged += int(отвергнут)
    return свод


def _отвергнут(вердикт: str, scheme: str) -> bool:
    """Считается ли исход отказом в выбранной схеме свёртки."""
    if вердикт in ("fail", str(Verdict.FAIL), "no"):
        return True
    if вердикт in ("unverifiable", str(Verdict.UNVERIFIABLE)):
        return scheme == СТРОГАЯ
    return False
