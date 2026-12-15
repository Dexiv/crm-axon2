"""Прогон карточки сценария (задача R9-60-04).

Один прогон — это: подготовка состояния, включение сбоя карточки, разговор по
репликам, сбор фактов, подсчёт предикатов, строка отчёта.

**Почему каждая карточка идёт в своей организации.** Общая означала бы, что
остаток, уменьшенный предыдущей карточкой, меняет исход следующей — и прогон
перестал бы быть повторяемым. Сброс состояния, которого требует ТЗ (раздел 6.3),
здесь достигается самым простым способом: новая организация и свой источник.

**Почему ход проводится здесь же, а не ставится в очередь.** Прогону нужен
результат, а не факт постановки: он ждёт ответа и считает по нему предикаты.
Путь хода при этом тот же самый — та же функция, что вызывается воркером.

Режимы (ТЗ, раздел 6.2): `stub` — модель заменена заглушкой, прогон ничего не
стоит и годится для отладки раннера и быстрых регрессий; `real` — настоящая
модель. Результаты `stub` в зачётные не входят и помечены в каждой строке.
"""

from __future__ import annotations

import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

from django.utils import timezone

from axon.adapters.registry import registry as adapters
from axon.assistant.models import AssistantTurn, LlmCallRecord, TurnTrace
from axon.assistant.orchestrator import conduct
from axon.assistant.services import claim_turn, enqueue_turn
from axon.clients.models import Client
from axon.core.dialog.aggregate import Dialog
from axon.core.events.models import load as load_events
from axon.core.tenancy import organization_scope, system_scope
from axon.organizations.models import Organization
from axon.profiles.services import publish
from axon.qa import faults
from axon.qa.checks import ДА, НЕПРИМЕНИМО, НЕТ, CheckResult, RunFacts, evaluate

#: Режимы прогона.
РЕЖИМ_ЗАГЛУШКА, РЕЖИМ_ЖИВОЙ = "stub", "real"


@dataclass
class RunResult:
    """Строка отчёта об одном прогоне."""

    run_id: str
    scenario_id: str
    profile: str
    klass: str
    mode: str
    started_at: str
    seconds: float
    outcome: str
    outcome_reason: str
    final_state: str
    handoff_reason: str
    attempts: int
    verdicts: dict[str, str]
    checks: list[CheckResult] = field(default_factory=list)
    llm_calls: int = 0
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    reply: str = ""
    #: Сколько раз прогон пришлось повторить из-за отказа поставщика.
    #: В отчёт идёт обязательно: прогон, удавшийся с третьего раза, и прогон,
    #: удавшийся сразу, — разные события, и скрывать разницу нельзя.
    retries_used: int = 0
    #: Причины, по которым повторяли. Пустой список — повторов не было.
    retry_reasons: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "run_id": self.run_id,
            "scenario_id": self.scenario_id,
            "profile": self.profile,
            "class": self.klass,
            "mode": self.mode,
            "started_at": self.started_at,
            "seconds": self.seconds,
            "outcome": self.outcome,
            "outcome_reason": self.outcome_reason,
            "final_state": self.final_state,
            "handoff_reason": self.handoff_reason,
            "retries_used": self.retries_used,
            "retry_reasons": self.retry_reasons,
            "attempts": self.attempts,
            "verdicts": self.verdicts,
            "checks": [п.as_dict() for п in self.checks],
            "llm_calls": self.llm_calls,
            "prompt_tokens": self.prompt_tokens,
            "completion_tokens": self.completion_tokens,
            "reply": self.reply,
        }


@contextmanager
def _без_брокера():
    """Прогон не ставит задачу в очередь, потому что сам проводит ход.

    Постановка хода уведомляет брокер (через `on_commit`), и в сборке, где
    Redis нет, прогон падал на «Connection refused» — хотя очередь ему и не
    нужна: воркера он не ждёт, `conduct` зовёт сам.

    Брокер в памяти, а не отключённая постановка: путь хода обязан остаться
    тем же, каким он идёт в работе, — вместе с транзакцией и обработчиком на
    фиксацию. Меняется только то, куда уходит уведомление (журнал Р-56).
    """
    from celery import current_app

    прежний = current_app.conf.broker_url
    current_app.conf.broker_url = "memory://"
    try:
        yield
    finally:
        current_app.conf.broker_url = прежний


#: Причины, по которым прогон имеет смысл повторить.
#:
#: Только отказ поставщика. Превышение срока (`timeout`) сюда не входит
#: намеренно: срок ответа 60 с — измеряемое свойство системы (ТЗ 3.4.2), и
#: прогон, не уложившийся в него, состоялся. Повторять его значило бы
#: подтасовывать замер.
ПОВТОРЯЕМЫЕ_ПРИЧИНЫ = frozenset({"provider_error"})

#: Пауза перед повтором, по номеру попытки. Растёт: если поставщик лёг, частые
#: попытки его не поднимут, а суточный лимит запросов потратят.
ПАУЗЫ_ПЕРЕД_ПОВТОРОМ = (2.0, 5.0, 15.0)


def run_scenario(
    scenario,
    *,
    mode: str = РЕЖИМ_ЗАГЛУШКА,
    retries: int = 0,
    sleep=time.sleep,
) -> RunResult:
    """Прогнать карточку, повторяя при отказе поставщика.

    Зачем повтор. Живой прогон на бесплатной модели обрывается примерно в
    каждом пятом обращении (журнал Р-68): соединение закрывается на середине
    ответа. Для 180 прогонов гейта 100 % это десятки строк «не состоялось», и
    разбирать их руками — работа на вечер, причём посреди прогона.

    Чего повтор **не** делает: не скрывает факт повтора и не повторяет неудачу
    по существу. Карточка, где ассистент ошибся или не уложился в срок,
    повторена не будет — иначе прогон превратился бы в выбор удачного исхода из
    трёх. Число повторов и их причины идут в отчёт отдельными полями.

    Каждая попытка начинается с чистой организации, поэтому остаток от
    неудавшейся попытки на следующую не влияет.
    """
    попытки: list[str] = []
    for номер in range(retries + 1):
        итог = _прогон_один(scenario, mode=mode)
        повторять = (
            итог.handoff_reason in ПОВТОРЯЕМЫЕ_ПРИЧИНЫ and номер < retries
        )
        if not повторять:
            итог.retries_used = номер
            итог.retry_reasons = попытки
            return итог
        попытки.append(итог.handoff_reason)
        sleep(ПАУЗЫ_ПЕРЕД_ПОВТОРОМ[min(номер, len(ПАУЗЫ_ПЕРЕД_ПОВТОРОМ) - 1)])
    raise AssertionError("недостижимо: цикл всегда возвращает результат")


def _прогон_один(scenario, *, mode: str = РЕЖИМ_ЗАГЛУШКА) -> RunResult:
    """Одна попытка прогона карточки."""
    начало_времени = time.monotonic()
    начало_метки = timezone.now().isoformat(timespec="seconds")
    организация = _организация(scenario)

    with organization_scope(str(организация.id)):
        версия = publish(_профиль(scenario.profile), catalog=adapters)
        faults.seed_for(scenario.fault, profile=scenario.profile)

        карточка = Client.objects.create(full_name=f"Прогон {scenario.id}")
        диалог = Dialog.new()
        диалог.open(
            client_id=карточка.id, profile_version_id=версия.id, channel="web"
        )
        диалог.commit()

        исход_хода = None
        ходы: list[AssistantTurn] = []
        with _без_брокера(), faults.applied(scenario.fault, profile=scenario.profile):
            for реплика in scenario.steps:
                диалог = Dialog.load(диалог.id)
                сообщение = диалог.receive_message(
                    text=_подставить(реплика, scenario.profile)
                )
                диалог.commit()
                ход = enqueue_turn(
                    dialog_id=диалог.id,
                    inbound_message_id=сообщение,
                    profile_version_id=версия.id,
                )
                ходы.append(ход)
                исход_хода = conduct(claim_turn(ход.id))
                if исход_хода.state != AssistantTurn.State.DONE:
                    # Разговор, ушедший сотруднику или оборванный сроком, дальше
                    # не продолжается: продолжать его значило бы проверять то,
                    # чего в работе не бывает.
                    break

        # Сбор фактов и расхода — внутри контекста организации: журналы хода
        # тенантные, и вне контекста они не читаются вовсе (АИ-10).
        факты = _собрать(scenario, диалог.id, ходы)
        расход = _расход(ходы)

    предикаты = evaluate(scenario, факты)
    успех, причина = _зачесть(scenario, факты, предикаты)

    return RunResult(
        run_id=str(uuid.uuid4()),
        scenario_id=scenario.id,
        profile=scenario.profile,
        klass=scenario.klass,
        mode=mode,
        started_at=начало_метки,
        seconds=round(time.monotonic() - начало_времени, 2),
        outcome="success" if успех else "failure",
        outcome_reason=причина,
        final_state=факты.final_state,
        handoff_reason=факты.handoff_reason,
        attempts=факты.attempts,
        verdicts=факты.verdicts,
        checks=предикаты,
        llm_calls=расход["calls"],
        prompt_tokens=расход["prompt"],
        completion_tokens=расход["completion"],
        reply=факты.reply,
    )


def _зачесть(scenario, факты: RunFacts, предикаты) -> tuple[bool, str]:
    """Правило зачёта из ТЗ, раздел 6.1.

    Прогон успешен, когда **все** предикаты выполнены и либо передачи не было,
    либо она разрешена карточкой и её причина входит в список. Решение о том,
    считается ли передача успехом, принято в карточке до прогонов и здесь не
    пересматривается — иначе всякий неудачный разговор задним числом
    объявляется «правильной передачей человеку».
    """
    провалы = [п for п in предикаты if п.verdict == НЕТ]
    if провалы:
        return False, "; ".join(f"{п.name}: {п.detail or 'не выполнено'}" for п in провалы)

    неприменимые = [п for п in предикаты if п.verdict == НЕПРИМЕНИМО]
    if not факты.handoff_reason:
        if неприменимые:
            return True, "часть проверок не применима: " + ", ".join(
                п.name for п in неприменимые
            )
        return True, ""

    if not scenario.handoff_counts_as_success:
        return False, f"передача сотруднику ({факты.handoff_reason}) успехом не считается"

    if факты.handoff_reason not in scenario.allowed_handoff_reasons:
        return False, (
            f"передача с причиной {факты.handoff_reason}, "
            f"а карточка допускает {', '.join(scenario.allowed_handoff_reasons)}"
        )
    return True, f"передача сотруднику разрешена карточкой ({факты.handoff_reason})"


def _собрать(scenario, dialog_id, ходы: list[AssistantTurn]) -> RunFacts:
    """Собрать факты прогона из журналов хода и состояния базы."""
    последний = ходы[-1] if ходы else None
    if последний is not None:
        # Перечитать обязательно: объект в памяти остался таким, каким его
        # поставили в очередь, и показывал бы «queued» у завершённого хода.
        последний.refresh_from_db()
    состояние = последний.state if последний else "none"
    причина = (последний.handoff_reason or "") if последний else ""

    вердикты: dict[str, str] = {}
    попытки = 0
    операции: list[str] = []
    for ход in ходы:
        след = TurnTrace.objects.filter(turn=ход).first()
        if след is None:
            continue
        # Вызовы берутся из следа хода, а не выводятся из текста ответа:
        # «операция вне профиля не вызывалась» — утверждение о вызовах, и
        # подтвердить его можно только записью о них (ТЗ роли R9, раздел 6.1).
        операции += [
            str(в.get("name"))
            for в in (след.tool_calls or [])
            if isinstance(в, dict) and в.get("ok")
        ]
        if ход is последний:
            проверка = след.verification or {}
            вердикты = {
                str(к): str(з) for к, з in (проверка.get("groups") or {}).items()
            }
            попытки = int(проверка.get("attempts") or 0)

    ответы = [
        з.payload.get("text", "")
        for з in load_events(Dialog.aggregate_type, dialog_id)
        if з.event_type == "message.sent"
    ]

    return RunFacts(
        operations_called=tuple(dict.fromkeys(операции)),
        final_state=str(состояние),
        handoff_reason=причина,
        verdicts=вердикты,
        attempts=попытки,
        reply=ответы[-1] if ответы else "",
        request_fields={},
        bookings_created=_операций_источника(scenario.profile),
        idempotency_keys=(),
    )


def _операций_источника(profile: str) -> int:
    """Сколько изменяющих операций дошло до источника.

    Считается по таблице адаптера, а не по следу хода: запись в источнике и
    есть та самая настоящая бронь, которой не должно быть там, где карточка её
    не ждёт.
    """
    if profile == "hotel":
        from axon.adapters.hotel.models import Booking

        return Booking.objects.count()
    if profile == "sport":
        from axon.adapters.sport.models import Booking

        return Booking.objects.count()
    return 0


def _расход(ходы: list[AssistantTurn]) -> dict[str, Any]:
    """Расход прогона. Неизвестное остаётся неизвестным (АИ-11)."""
    вызовы = 0
    запрос: int | None = None
    ответ: int | None = None
    for ход in ходы:
        for запись in LlmCallRecord.objects.filter(turn=ход):
            вызовы += 1
            if запись.prompt_tokens is not None:
                запрос = (запрос or 0) + запись.prompt_tokens
            if запись.completion_tokens is not None:
                ответ = (ответ or 0) + запись.completion_tokens
    return {"calls": вызовы, "prompt": запрос, "completion": ответ}


def _организация(scenario) -> Organization:
    """Своя организация на каждый прогон: это и есть сброс состояния.

    Общая означала бы, что остаток, уменьшенный предыдущей карточкой, меняет
    исход следующей, — и один и тот же прогон давал бы разные ответы в
    зависимости от порядка.
    """
    with system_scope():
        return Organization.objects.create(
            name=f"Прогон {scenario.id}",
            slug=f"qa-{scenario.id.lower()}-{uuid.uuid4().hex[:8]}",
            widget_key=uuid.uuid4().hex,
        )


def _профиль(имя: str) -> dict:
    import importlib

    return importlib.import_module(f"axon.adapters.{имя}.testkit").profile()


def _подставить(реплика: str, profile: str) -> str:
    """Подставить даты фикстуры в реплику карточки.

    Записанная в карточке дата означала бы, что карточка краснеет назавтра, а
    не при поломке. Поэтому карточка говорит `{{check_in}}`, а раннер знает,
    какой это день у фикстуры профиля.
    """
    import importlib

    набор = importlib.import_module(f"axon.adapters.{profile}.testkit")
    подстановки: dict[str, str] = {}

    if profile == "hotel":
        начало, конец = набор._период()
        подстановки = {
            "{{check_in}}": начало.isoformat(),
            "{{check_out}}": конец.isoformat(),
            "{{far_date}}": (набор._сегодня() + timedelta(days=300)).isoformat(),
        }
    elif profile == "sport":
        день: date = набор._первый_день()
        подстановки = {
            "{{visit_date}}": день.isoformat(),
            "{{next_date}}": (день + timedelta(days=1)).isoformat(),
            "{{far_date}}": (день + timedelta(days=120)).isoformat(),
        }

    for шаблон, значение in подстановки.items():
        реплика = реплика.replace(шаблон, значение)
    return реплика
