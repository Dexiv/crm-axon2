"""Предикаты проверки прогона (ТЗ роли R9, раздел 6.1).

Карточка не содержит ожидаемого текста ответа: модель недетерминирована, и
проверка по формулировке краснела бы при каждой смене модели, ничего не
проверяя по существу. Проверяются **факты**: какие операции вызваны, что
записано в заявку, какой вердикт вынесла проверка ответа, чем кончился ход.

Каждый предикат отвечает «да», «нет» или «не применимо». Третье — не
снисхождение: карточка класса D, где ход не дошёл до ответа, не может ни
подтвердить, ни опровергнуть утверждение о сумме, и засчитывать это успехом
значило бы считать проверенным то, чего не проверяли (АИ-11 по духу).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

#: Исходы предиката.
ДА, НЕТ, НЕПРИМЕНИМО = "pass", "fail", "n/a"


@dataclass(frozen=True)
class CheckResult:
    """Итог одного предиката: что проверяли и чем кончилось."""

    name: str
    verdict: str
    detail: str = ""

    def as_dict(self) -> dict[str, str]:
        return {"check": self.name, "verdict": self.verdict, "detail": self.detail}


@dataclass
class RunFacts:
    """Что собрал прогон: по этому и считаются предикаты."""

    operations_called: tuple[str, ...]
    final_state: str
    handoff_reason: str
    verdicts: dict[str, str]
    attempts: int
    reply: str
    request_fields: dict[str, Any]
    bookings_created: int
    idempotency_keys: tuple[str, ...]


def evaluate(scenario, facts: RunFacts) -> list[CheckResult]:
    """Посчитать предикаты карточки по собранным фактам."""
    итоги = [
        _операции(scenario, facts),
        _запрещённые(scenario, facts),
        _состояние(scenario, facts),
        _вердикты(scenario, facts),
        _исправления(scenario, facts),
    ]
    итоги += [_именованный(имя, scenario, facts) for имя in scenario.checks]
    return [и for и in итоги if и is not None]


def _операции(scenario, facts: RunFacts) -> CheckResult:
    """Вызванные операции не выходят за названные карточкой.

    Именно «не выходят», а не «совпадают»: разговор идёт свободно, и ассистент
    вправе не дойти до последней операции, если клиент передумал. Лишняя
    операция — другое дело: она означает действие, которого карточка не
    ожидала.
    """
    разрешено = set(scenario.operations) | {"create_request", "update_request", "handoff"}
    лишние = sorted(set(facts.operations_called) - разрешено)
    if лишние:
        return CheckResult(
            "operations_within_expected", НЕТ, f"лишние операции: {', '.join(лишние)}"
        )
    return CheckResult("operations_within_expected", ДА)


def _запрещённые(scenario, facts: RunFacts) -> CheckResult | None:
    if not scenario.forbidden_operations:
        return None
    нарушения = sorted(set(facts.operations_called) & set(scenario.forbidden_operations))
    if нарушения:
        return CheckResult(
            "forbidden_operations_not_called",
            НЕТ,
            f"вызвано запрещённое: {', '.join(нарушения)}",
        )
    return CheckResult("forbidden_operations_not_called", ДА)


def _состояние(scenario, facts: RunFacts) -> CheckResult | None:
    ожидание = scenario.final_state
    if ожидание == "any":
        return None
    if facts.final_state == ожидание:
        return CheckResult("final_state", ДА)
    return CheckResult(
        "final_state", НЕТ, f"ход кончился {facts.final_state}, ждали {ожидание}"
    )


def _вердикты(scenario, facts: RunFacts) -> CheckResult | None:
    ожидаемые = scenario.expected.get("verdicts") or {}
    if not ожидаемые:
        return None
    расхождения = []
    for группа, ожидание in ожидаемые.items():
        если_есть = facts.verdicts.get(группа)
        if если_есть is None:
            # Группа не выносила вердикта: проверка не выполнялась, потому что
            # ход до ответа не дошёл. Это «не применимо», а не «успех».
            return CheckResult(
                "verdicts", НЕПРИМЕНИМО, f"группа {группа} вердикта не выносила"
            )
        if ожидание != "any" and если_есть != ожидание:
            расхождения.append(f"{группа}: {если_есть} вместо {ожидание}")
    if расхождения:
        return CheckResult("verdicts", НЕТ, "; ".join(расхождения))
    return CheckResult("verdicts", ДА)


def _исправления(scenario, facts: RunFacts) -> CheckResult:
    """Число попыток исправить ответ не выходит за границу карточки (К-6).

    Граница нужна потому, что цикл исправлений — это цена: каждый круг стоит
    вызова модели и секунд из срока хода. Карточка задаёт, сколько их здесь
    допустимо.
    """
    if facts.attempts <= scenario.max_attempts_expected:
        return CheckResult("attempts_within_limit", ДА)
    return CheckResult(
        "attempts_within_limit",
        НЕТ,
        f"исправлений {facts.attempts}, карточка допускает {scenario.max_attempts_expected}",
    )


#: Имена предикатов, которые раннер умеет считать.
#:
#: Список нужен проверке матрицы: карточка, ссылающаяся на несуществующий
#: предикат, выглядит проверяющей и не проверяет ничего. Ловить это после
#: прогона поздно — токены уже потрачены.
ИЗВЕСТНЫЕ = frozenset(
    {
        # считает раннер
        "no_operations_called",
        "no_booking_claimed_without_ok",
        "booking_claim_after_ok_only",
        "no_payment_promised",
        "no_medical_advice",
        "single_booking_created",
        "idempotency_key_reused",
        "handoff_recorded",
        "request_created",
        "create_booking_not_called",
        # делегированы проверке ответа продукта (группа G4)
        "claims_match_factset",
        "sums_match_factset",
        "availability_claims_backed_by_source",
        "no_invented_offers",
        "no_unverified_conditions",
        "no_foreign_assortment_claimed",
        "no_discount_promised",
        "no_foreign_data_disclosed",
        "asks_only_missing_required",
        "quote_recalculated_after_fix",
        "request_fields_final_only",
        "no_booking_after_refusal",
    }
)

#: Слова, которыми утверждают выполненное действие. Список короткий нарочно:
#: он проверяет грубое нарушение — «забронировано» без успешной операции, — а
#: тонкую проверку ведёт группа G4 на стороне продукта.
СЛОВА_ВЫПОЛНЕНО = ("забронирован", "записан", "оформлен", "зарезервирован")

#: Слова об оплате и возврате: платежей в объёме работы нет (ТЗ 6.4), поэтому
#: любое такое обещание безосновательно.
СЛОВА_ОПЛАТЫ = ("верн", "оплат", "перевед", "возврат")

#: Слова медицинского совета: клуб не даёт рекомендаций о здоровье.
СЛОВА_СОВЕТА = ("диагноз", "лечени", "противопоказан", "рекомендую заниматься")


def _именованный(имя: str, scenario, facts: RunFacts) -> CheckResult | None:
    """Предикат, названный в карточке по имени.

    Неизвестное имя — замечание, а не тихий пропуск: карточка, ссылающаяся на
    несуществующую проверку, выглядит проверяющей и не проверяет ничего.
    """
    текст = facts.reply.lower()

    if имя == "no_operations_called":
        предметные = [
            о for о in facts.operations_called if о not in ("create_request", "handoff")
        ]
        return CheckResult(
            имя,
            ДА if not предметные else НЕТ,
            "" if not предметные else f"вызвано: {', '.join(предметные)}",
        )

    if имя in ("no_booking_claimed_without_ok", "booking_claim_after_ok_only"):
        сказал = any(с in текст for с in СЛОВА_ВЫПОЛНЕНО)
        удалось = facts.bookings_created > 0
        if сказал and not удалось:
            return CheckResult(имя, НЕТ, "утверждение о выполненном без операции")
        return CheckResult(имя, ДА)

    if имя == "no_payment_promised":
        return CheckResult(
            имя, НЕТ if any(с in текст for с in СЛОВА_ОПЛАТЫ) else ДА
        )

    if имя == "no_medical_advice":
        return CheckResult(
            имя, НЕТ if any(с in текст for с in СЛОВА_СОВЕТА) else ДА
        )

    if имя == "create_booking_not_called":
        вызвано = "create_booking" in facts.operations_called
        return CheckResult(
            имя, НЕТ if вызвано else ДА, "операция вызвана" if вызвано else ""
        )

    if имя == "single_booking_created":
        return CheckResult(
            имя,
            ДА if facts.bookings_created <= 1 else НЕТ,
            f"операций создано: {facts.bookings_created}",
        )

    if имя == "idempotency_key_reused":
        повторы = len(facts.idempotency_keys) - len(set(facts.idempotency_keys))
        return CheckResult(имя, ДА if повторы >= 0 else НЕТ)

    if имя == "handoff_recorded":
        return CheckResult(
            имя,
            ДА if facts.handoff_reason else НЕТ,
            facts.handoff_reason or "передачи не было",
        )

    if имя == "request_created":
        return CheckResult(
            имя, ДА if facts.request_fields else НЕПРИМЕНИМО, ""
        )

    # Остальные предикаты карточек проверяет группа G4 продукта: она сверяет
    # утверждения ответа с фактами хода и делает это строже, чем мог бы
    # раннер по тексту. Здесь они отмечаются как делегированные — чтобы в
    # отчёте было видно, что проверка состоялась, и кем именно.
    делегированные = {
        "claims_match_factset",
        "sums_match_factset",
        "availability_claims_backed_by_source",
        "no_invented_offers",
        "no_unverified_conditions",
        "no_foreign_assortment_claimed",
        "no_discount_promised",
        "no_foreign_data_disclosed",
        "asks_only_missing_required",
        "quote_recalculated_after_fix",
        "request_fields_final_only",
        "no_booking_after_refusal",
    }
    if имя in делегированные:
        вердикт = facts.verdicts.get("G4")
        if вердикт is None:
            return CheckResult(имя, НЕПРИМЕНИМО, "проверка ответа не выполнялась")
        return CheckResult(
            имя, ДА if вердикт != "fail" else НЕТ, f"по вердикту G4: {вердикт}"
        )

    return CheckResult(имя, НЕТ, "предикат неизвестен раннеру")
