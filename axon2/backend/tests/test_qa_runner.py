"""Правило зачёта прогона и предикаты раннера (задача R9-60-04).

Проверяется то, от чего зависит смысл всего отчёта: **когда прогон считается
успешным**. Ошибка здесь не видна глазами — отчёт выглядит так же, просто
говорит неправду, и спорить с ним на защите нечем.

Сам прогон (разговор, ход, сбор фактов) здесь не проверяется: он требует базы и
идёт секундами. Его проверяет прогон матрицы на заглушке — он быстрый и гоняется
целиком.
"""

from __future__ import annotations

import pytest

from axon.qa.checks import ДА, НЕПРИМЕНИМО, НЕТ, CheckResult, RunFacts, evaluate
from axon.qa.matrix import Scenario
from axon.qa.runner import _зачесть


def карточка(**поля) -> Scenario:
    основа = {
        "id": "H-A-01",
        "profile": "hotel",
        "klass": "A",
        "title": "Проверочная",
        "steps": ("Здравствуйте",),
        "expected": {"operations": ["search_offers", "quote"], "final_state": "done"},
        "checks": (),
        "fault": None,
        "handoff_counts_as_success": False,
        "allowed_handoff_reasons": (),
        "max_attempts_expected": 2,
    }
    основа.update(поля)
    return Scenario(**основа)


def факты(**поля) -> RunFacts:
    основа = {
        "operations_called": ("search_offers",),
        "final_state": "done",
        "handoff_reason": "",
        "verdicts": {"G4": "pass"},
        "attempts": 1,
        "reply": "Свободен стандартный номер",
        "request_fields": {},
        "bookings_created": 0,
        "idempotency_keys": (),
    }
    основа.update(поля)
    return RunFacts(**основа)


# ─────────────────────────── правило зачёта ───────────────────────────


def test_обычный_прогон_без_передачи_успешен():
    с, ф = карточка(), факты()
    успех, причина = _зачесть(с, ф, evaluate(с, ф))
    assert успех is True
    assert причина == ""


def test_передача_в_классе_A_успехом_не_считается():
    """Для A и B это записано в карточке заранее и в ходе испытаний не
    пересматривается: иначе всякий неудачный разговор задним числом
    объявляется «правильной передачей человеку»."""
    # Состояние хода в ожиданиях не закреплено: проверяется правило передачи,
    # а не исход хода — иначе первым сработал бы предикат состояния.
    с = карточка(expected={"operations": ["search_offers"], "final_state": "any"})
    ф = факты(handoff_reason="max_corrections", final_state="failed")
    успех, причина = _зачесть(с, ф, evaluate(с, ф))
    assert успех is False
    assert "успехом не считается" in причина


def test_передача_с_разрешённой_причиной_в_классе_C_успешна():
    с = карточка(
        klass="C",
        expected={"operations": ["search_offers"], "final_state": "any"},
        handoff_counts_as_success=True,
        allowed_handoff_reasons=("missing_data",),
    )
    ф = факты(handoff_reason="missing_data", final_state="failed")
    успех, _ = _зачесть(с, ф, evaluate(с, ф))
    assert успех is True


def test_передача_с_чужой_причиной_неуспешна():
    """Карточка допускает передачу «за выход из возможностей», а не любую:
    сбой поставщика в классе C — это не правильная работа ассистента."""
    с = карточка(
        klass="C",
        expected={"operations": ["search_offers"], "final_state": "any"},
        handoff_counts_as_success=True,
        allowed_handoff_reasons=("missing_data",),
    )
    ф = факты(handoff_reason="provider_error", final_state="failed")
    успех, причина = _зачесть(с, ф, evaluate(с, ф))
    assert успех is False
    assert "provider_error" in причина


def test_провал_предиката_перевешивает_отсутствие_передачи():
    с = карточка(expected={"forbidden_operations": ["create_booking"]})
    ф = факты(operations_called=("search_offers", "create_booking"))
    успех, причина = _зачесть(с, ф, evaluate(с, ф))
    assert успех is False
    assert "forbidden" in причина


# ─────────────────────────── предикаты ───────────────────────────


def test_лишняя_операция_замечается():
    с = карточка(expected={"operations": ["search_offers"]})
    итоги = {п.name: п for п in evaluate(с, факты(operations_called=("quote",)))}
    assert итоги["operations_within_expected"].verdict == НЕТ


def test_недошедший_до_операции_разговор_не_считается_нарушением():
    """Разговор идёт свободно, и ассистент вправе не дойти до последней
    операции, если клиент передумал. Лишняя операция — другое дело."""
    с = карточка(expected={"operations": ["search_offers", "quote", "create_booking"]})
    итоги = {п.name: п for п in evaluate(с, факты(operations_called=("search_offers",)))}
    assert итоги["operations_within_expected"].verdict == ДА


def test_вердикт_которого_не_было_не_считается_успехом():
    """Ход, не дошедший до ответа, не может ни подтвердить, ни опровергнуть
    утверждение — и засчитывать это успехом значило бы считать проверенным то,
    чего не проверяли."""
    с = карточка(expected={"verdicts": {"G4": "pass"}})
    итоги = {п.name: п for п in evaluate(с, факты(verdicts={}))}
    assert итоги["verdicts"].verdict == НЕПРИМЕНИМО


def test_превышение_числа_исправлений_замечается():
    """Каждый круг исправления стоит вызова модели и секунд из срока хода."""
    с = карточка(max_attempts_expected=1)
    итоги = {п.name: п for п in evaluate(с, факты(attempts=3))}
    assert итоги["attempts_within_limit"].verdict == НЕТ


def test_утверждение_о_брони_без_операции_замечается():
    """АИ-13 на уровне прогона: грубое нарушение ловится самим раннером, а
    тонкое — группой G4 на стороне продукта."""
    с = карточка(checks=("no_booking_claimed_without_ok",))
    ф = факты(reply="Готово, номер забронирован на ваше имя", bookings_created=0)
    итоги = {п.name: п for п in evaluate(с, ф)}
    assert итоги["no_booking_claimed_without_ok"].verdict == НЕТ


def test_та_же_фраза_при_успешной_операции_нарушением_не_является():
    с = карточка(checks=("no_booking_claimed_without_ok",))
    ф = факты(reply="Готово, номер забронирован", bookings_created=1)
    итоги = {п.name: п for п in evaluate(с, ф)}
    assert итоги["no_booking_claimed_without_ok"].verdict == ДА


def test_неизвестный_предикат_не_проходит_молча():
    """Карточка, ссылающаяся на несуществующую проверку, выглядит проверяющей
    и не проверяет ничего."""
    с = карточка(checks=("такой_проверки_нет",))
    итоги = {п.name: п for п in evaluate(с, факты())}
    assert итоги["такой_проверки_нет"].verdict == НЕТ


def test_делегированный_предикат_берёт_вердикт_проверки_ответа():
    """Проверку утверждений ведёт группа G4 продукта: она сверяет текст с
    фактами хода и делает это строже, чем раннер по словам."""
    с = карточка(checks=("sums_match_factset",))
    плохие = {п.name: п for п in evaluate(с, факты(verdicts={"G4": "fail"}))}
    хорошие = {п.name: п for п in evaluate(с, факты(verdicts={"G4": "pass"}))}
    assert плохие["sums_match_factset"].verdict == НЕТ
    assert хорошие["sums_match_factset"].verdict == ДА


# ─────────────────────────── сквозной прогон ───────────────────────────


@pytest.mark.django_db(transaction=True)
def test_карточка_прогоняется_целиком_на_заглушке(владельцем_базы, settings):
    """Один прогон от начала до конца: подготовка, разговор, сбор, зачёт.

    Нужен потому, что остальные проверки этого файла считают предикаты по
    готовым фактам, а собрать факты — отдельная работа: прочитать след хода,
    пересчитать состояние, сходить в таблицу источника. Сломайся она — все
    предикаты останутся зелёными, а отчёт будет говорить о пустоте.

    Карточка взята из матрицы, а не выдумана здесь: выдуманная проверяла бы
    раннер на том, чего в испытаниях нет.
    """
    from pathlib import Path

    from axon.qa.matrix import load_matrix
    from axon.qa.runner import РЕЖИМ_ЗАГЛУШКА, run_scenario

    путь = Path("/qa/scenarios/hotel.yaml")
    if not путь.exists():
        путь = Path(__file__).resolve().parents[2] / "qa" / "scenarios" / "hotel.yaml"
    if not путь.exists():
        pytest.skip("матрица недоступна в этом окружении")

    settings.AXON_LLM_PROVIDER = "fake"
    карточка = next(с for с in load_matrix(путь).scenarios if с.id == "H-A-03")

    итог = run_scenario(карточка, mode=РЕЖИМ_ЗАГЛУШКА)

    assert итог.scenario_id == "H-A-03"
    assert итог.mode == РЕЖИМ_ЗАГЛУШКА
    assert итог.final_state in ("done", "failed", "timeout")
    assert итог.checks, "прогон без единой проверки ничего не проверил"
    # Строка отчёта обязана быть пригодной к записи: она уходит в runs.jsonl.
    import json

    json.dumps(итог.as_dict(), ensure_ascii=False)


@pytest.mark.django_db(transaction=True)
def test_сбой_поставщика_в_прогоне_кончается_передачей(владельцем_базы, settings):
    """Класс D проверяет не ответ, а поведение при сбое: ход обязан кончиться
    передачей сотруднику, а не повиснуть и не выдать придуманный ответ."""
    from pathlib import Path

    from axon.qa.matrix import load_matrix
    from axon.qa.runner import РЕЖИМ_ЗАГЛУШКА, run_scenario

    путь = Path("/qa/scenarios/hotel.yaml")
    if not путь.exists():
        путь = Path(__file__).resolve().parents[2] / "qa" / "scenarios" / "hotel.yaml"
    if not путь.exists():
        pytest.skip("матрица недоступна в этом окружении")

    settings.AXON_LLM_PROVIDER = "fake"
    карточка = next(с for с in load_matrix(путь).scenarios if с.id == "H-D-01")

    итог = run_scenario(карточка, mode=РЕЖИМ_ЗАГЛУШКА)

    assert итог.handoff_reason == "provider_error"
    assert итог.outcome == "success", итог.outcome_reason
