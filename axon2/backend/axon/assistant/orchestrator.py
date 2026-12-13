"""Оркестратор хода ассистента (К-4, К-9, задачи R4-60-11…13).

Ход — это путь от входящего сообщения до ответа клиенту или до передачи
диалога сотруднику. Здесь он собран целиком, и каждое его свойство взято из
контракта, а не из удобства:

* **срок 60 секунд жёсткий** (ТЗ 3.4.2). Поставщику передаётся остаток бюджета, а
  не константа: иначе два исправления ответа гарантированно выводят ход за срок;
* **сбой модели не обрушивает ни ход, ни CRM** (АИ-14): он превращается в
  передачу диалога сотруднику с кодом причины из закрытого перечня К-4 п. 4;
* **поздний результат не отправляется** (К-4 п. 3). Перед отправкой состояние
  перечитывается под блокировкой, и если диалог за это время перехватил
  сотрудник, ответ уходит в журнал с состоянием «отброшен», а не клиенту: два
  голоса в одном разговоре хуже молчания;
* **каждый вызов модели попадает в журнал**, включая неудавшийся. Расход пишется
  как есть: неизвестный остаётся неизвестным, нулями он не заменяется (АИ-11).

Чего в этом куске ещё НЕТ и что добавляется следующим шагом: вызов инструментов
(К-7), проверка ответа правилами G1–G5 (К-6) и цикл исправления. Этапы для них в
следе хода уже предусмотрены — список этапов задан контрактом К-9, и дописывать
его задним числом значило бы менять формат журнала после начала измерений.
"""

from __future__ import annotations

import logging
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Iterator

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from axon.adapters.common.profile import ProfileSnapshot, read_profile
from axon.assistant.context import DialogMessage, build_messages, build_system_instruction
from axon.assistant.models import AssistantTurn, LlmCallRecord, TurnTrace
from axon.assistant.services import finish_turn, seconds_left
from axon.core.dialog.aggregate import Dialog
from axon.core.events.aggregate import DomainError
from axon.core.events.models import ConcurrencyError
from axon.core.ports.llm_provider import (
    CostSource,
    GenerationParams,
    LlmProvider,
    LlmRequest,
    LlmResponse,
    params_hash,
)
from axon.providers.registry import registry

logger = logging.getLogger(__name__)

#: Этапы хода (К-9). Имена заданы контрактом: по ним собираются p50 и p95, и
#: переименование этапа обесценивает уже снятые измерения.
STAGE_CONTEXT = "context_build"
STAGE_CALL = "llm_call_{номер}"
STAGE_SEND = "send"

#: Коды причин передачи сотруднику (К-4 п. 4). Перечень закрытый: расширение —
#: только новым ADR, и проверяет это сам агрегат диалога.
REASON_TIMEOUT = "timeout"
REASON_PROVIDER = "provider_error"
REASON_MISSING_DATA = "missing_data"


@dataclass
class TurnOutcome:
    """Чем кончился ход."""

    state: str
    outbound_message_id: uuid.UUID | None = None
    handoff_reason: str = ""
    error_code: str = ""


@dataclass
class Stages:
    """Запись времён этапов для следа хода (К-9).

    Этап пишется и тогда, когда он завершился отказом: прогон, в котором модель
    не ответила, — такой же материал для отчёта о надёжности, как успешный.
    """

    items: list[dict] = field(default_factory=list)

    @contextmanager
    def step(self, name: str) -> Iterator[None]:
        начало = timezone.now()
        try:
            yield
        finally:
            конец = timezone.now()
            self.items.append(
                {
                    "name": name,
                    "started_at": начало.isoformat(),
                    "finished_at": конец.isoformat(),
                    "ms": int((конец - начало).total_seconds() * 1000),
                }
            )

    @property
    def total_ms(self) -> int:
        return sum(э["ms"] for э in self.items)


def select_provider() -> LlmProvider:
    """Поставщик из настройки. Ветвлений по его имени в оркестраторе нет.

    Это и есть требование ТЗ 3.2.2 в исполнении: замена поставщика — значение
    переменной окружения, а не правка кода. По умолчанию стоит заглушка, чтобы
    случайный запуск не стоил денег.
    """
    return registry.create(settings.AXON_LLM_PROVIDER)


def conduct(
    ход: AssistantTurn,
    *,
    provider: LlmProvider | None = None,
    params: GenerationParams | None = None,
) -> TurnOutcome:
    """Провести ход целиком. Исключений наружу не выпускает.

    Поставщик принимается параметром не ради гибкости, а ради проверок: задержку
    в семьдесят секунд, отказ поставщика и исчерпание попыток надо уметь
    воспроизводить, не обращаясь к настоящей модели.
    """
    поставщик = provider or select_provider()
    параметры = params or GenerationParams()
    этапы = Stages()
    исход = TurnOutcome(state=AssistantTurn.State.FAILED)

    try:
        with этапы.step(STAGE_CONTEXT):
            диалог = Dialog.load(ход.dialog_id)
            профиль = read_profile(str(ход.profile_version_id))
            запрос = _собрать_запрос(ход, профиль)

        # Уведомление «ответ готовится» уходит до вызова модели: клиент не должен
        # смотреть в пустой экран, пока идёт самая долгая часть хода.
        _сообщить_о_начале(диалог, ход)

        остаток = seconds_left(ход)
        if остаток <= 0:
            return _по_таймауту(ход, "срок вышел до вызова модели")

        with этапы.step(STAGE_CALL.format(номер=ход.attempts + 1)):
            ответ = поставщик.generate(
                LlmRequest(
                    system=запрос.system,
                    messages=запрос.messages,
                    tools=запрос.tools,
                    params=параметры,
                    timeout_s=остаток,
                )
            )
        record_llm_call(ход, поставщик, ответ, параметры)

        if ответ.timed_out:
            return _по_таймауту(ход, ответ.error_code or "")
        if ответ.failed:
            исход = _передать(
                ход, REASON_PROVIDER, error_code=ответ.error_code or ""
            )
        elif not (ответ.text or "").strip():
            # Пустой ответ отправлять нельзя: клиент получил бы пустую реплику и
            # решил, что система сломалась. Это случай «нет данных для ответа».
            исход = _передать(ход, REASON_MISSING_DATA)
        else:
            with этапы.step(STAGE_SEND):
                исход = _отправить_или_отбросить(ход, ответ.text)
    except Exception:  # noqa: BLE001 — ход не вправе обрушить воркер
        # Необработанное исключение здесь означало бы повторную доставку задачи
        # и, возможно, второй ответ клиенту. Диалог уходит сотруднику.
        logger.exception("Ход %s: необработанный сбой оркестратора", ход.id)
        исход = _передать(ход, REASON_PROVIDER, error_code="E_INTERNAL")
    finally:
        _записать_след(ход, этапы, поставщик, исход)

    return исход


def expire_turn(turn_id: uuid.UUID | str) -> bool:
    """Закрыть ход по истечении срока. Возвращает `False`, если он уже закрыт.

    Вызывается сторожевой задачей. Блокировка строки хода держится до конца:
    пока сторож закрывает ход, исполняющий его воркер не сможет записать ответ,
    а после снятия блокировки увидит состояние «истёк срок» и отбросит результат
    (К-4 п. 3). Без блокировки оба успели бы: клиент получил бы и уведомление о
    задержке, и ответ.
    """
    with transaction.atomic():
        ход = AssistantTurn.objects.select_for_update().get(pk=turn_id)
        if ход.is_final:
            return False
        _по_таймауту(ход, "сторож: срок вышел")
        return True


# ─────────────────────────── составные части ───────────────────────────


@dataclass(frozen=True)
class _Запрос:
    system: str
    messages: list
    tools: list = field(default_factory=list)


def _собрать_запрос(
    ход: AssistantTurn, профиль: ProfileSnapshot
) -> _Запрос:
    """Контекст хода: инструкция из профиля, история — из событий диалога."""
    _, события = Dialog.load_with_events(ход.dialog_id)
    история = [
        DialogMessage(
            author=запись.payload.get("author", "client"),
            text=запись.payload.get("text", ""),
        )
        for запись in события
        if запись.event_type in ("message.received", "message.sent")
    ]
    return _Запрос(
        system=build_system_instruction(
            company_name=профиль.company_name,
            services=sorted(профиль.titles().items()),
            style_hint=профиль.style_hint,
            locale=профиль.locale or "ru-RU",
            currency=профиль.currency,
        ),
        messages=build_messages(история),
    )


def _сообщить_о_начале(диалог: Dialog, ход: AssistantTurn) -> None:
    """Событие «ход начат». Сбой здесь ход не останавливает.

    Уведомление — удобство клиента, а не часть обязательства: не записалось —
    ответ всё равно надо дать. Останавливать ход из-за несостоявшейся индикации
    значило бы поменять местами важное и второстепенное.
    """
    try:
        диалог.assistant_started(turn_id=ход.id)
        диалог.commit()
    except (DomainError, ConcurrencyError) as сбой:
        logger.info("Ход %s: уведомление о начале не записано (%s)", ход.id, сбой)


def _отправить_или_отбросить(ход: AssistantTurn, текст: str) -> TurnOutcome:
    """Отправить ответ, если за время хода ничего не изменилось (К-4 п. 3).

    Проверка под блокировкой строки хода, а состояние диалога перечитывается
    заново. Двух преград здесь не для надёжности, а потому что они закрывают
    разные пути: блокировка — повторную доставку задачи, перечитывание — перехват
    диалога сотрудником, случившийся между вызовом модели и отправкой.

    Третья преграда — оптимистическая блокировка журнала событий: если перехват
    записан после того, как мы прочитали диалог, запись ответа отвергается
    базой, и это тоже «отброшен», а не отправка.
    """
    try:
        with transaction.atomic():
            свежий = AssistantTurn.objects.select_for_update().get(pk=ход.id)
            if свежий.state != AssistantTurn.State.RUNNING:
                return _отброшен(ход, f"состояние хода {свежий.state}")

            диалог = Dialog.load(ход.dialog_id)
            if диалог.led_by_human:
                return _отброшен(ход, "диалог перехвачен сотрудником")

            message_id = диалог.send_assistant_message(text=текст, turn_id=ход.id)
            диалог.commit()
    except ConcurrencyError:
        # В диалог записали, пока мы готовили ответ. Что именно — неважно:
        # состояние изменилось, и отправлять по устаревшему нельзя.
        return _отброшен(ход, "состояние диалога изменилось во время хода")
    except DomainError as сбой:
        # Сюда попадает и остановка автоответов после перехвата: агрегат
        # отказывает в отправке сам (К-5 п. 3).
        return _отброшен(ход, str(сбой))

    finish_turn(ход, state=AssistantTurn.State.DONE, outbound_message_id=message_id)
    return TurnOutcome(state=AssistantTurn.State.DONE, outbound_message_id=message_id)


def _отброшен(ход: AssistantTurn, причина: str) -> TurnOutcome:
    logger.info("Ход %s отброшен: %s", ход.id, причина)
    finish_turn(ход, state=AssistantTurn.State.DISCARDED, error_code="")
    return TurnOutcome(state=AssistantTurn.State.DISCARDED)


def _по_таймауту(ход: AssistantTurn, причина: str) -> TurnOutcome:
    """Срок хода истёк: уведомить клиента и передать диалог сотруднику.

    Уведомление идёт первым: по ТЗ 3.4.2 клиент узнаёт о задержке не позднее 5 с
    после срабатывания лимита, а передача сотруднику — действие более долгое.
    """
    logger.info("Ход %s: срок истёк (%s)", ход.id, причина)
    try:
        диалог = Dialog.load(ход.dialog_id)
        диалог.assistant_timed_out(turn_id=ход.id)
        диалог.commit()
    except (DomainError, ConcurrencyError) as сбой:
        logger.info("Ход %s: уведомление о задержке не записано (%s)", ход.id, сбой)

    _передать(ход, REASON_TIMEOUT, state=AssistantTurn.State.TIMEOUT)
    return TurnOutcome(state=AssistantTurn.State.TIMEOUT, handoff_reason=REASON_TIMEOUT)


def _передать(
    ход: AssistantTurn,
    причина: str,
    *,
    state: str = AssistantTurn.State.FAILED,
    error_code: str = "",
) -> TurnOutcome:
    """Передать диалог сотруднику с кодом причины (К-4 п. 4)."""
    try:
        диалог = Dialog.load(ход.dialog_id)
        диалог.handoff(reason_code=причина, turn_id=ход.id)
        диалог.commit()
    except (DomainError, ConcurrencyError) as сбой:
        # Диалог уже ведёт сотрудник либо он закрыт: передавать некому и незачем.
        logger.info("Ход %s: передача не записана (%s)", ход.id, сбой)

    finish_turn(ход, state=state, handoff_reason=причина, error_code=error_code)
    return TurnOutcome(state=state, handoff_reason=причина, error_code=error_code)


# ─────────────────────────── телеметрия (К-9) ───────────────────────────


def record_llm_call(
    ход: AssistantTurn,
    поставщик: LlmProvider,
    ответ: LlmResponse,
    параметры: GenerationParams,
) -> LlmCallRecord:
    """Записать вызов модели. Неизвестный расход остаётся неизвестным (АИ-11)."""
    расход = ответ.usage
    известен = расход is not None and расход.cost_source is not CostSource.UNKNOWN
    return LlmCallRecord.objects.create(
        turn=ход,
        provider=поставщик.name,
        model=поставщик.model,
        params_hash=params_hash(параметры, model=поставщик.model),
        prompt_tokens=расход.prompt_tokens if расход else None,
        completion_tokens=расход.completion_tokens if расход else None,
        cost_amount_minor=расход.cost_amount_minor if известен else None,
        cost_currency=(расход.cost_currency or "") if известен else "",
        cost_source=(
            расход.cost_source if расход else CostSource.UNKNOWN
        ),
        latency_ms=ответ.latency_ms,
        timed_out=ответ.timed_out,
        error_code=ответ.error_code or "",
    )


def _записать_след(
    ход: AssistantTurn, этапы: Stages, поставщик: LlmProvider, исход: TurnOutcome
) -> None:
    """След хода: времена этапов и исход (К-9).

    Пишется в `finally`, то есть и при сбое тоже. След, появляющийся только у
    удачных ходов, показал бы в отчёте о надёжности сплошной успех.
    """
    try:
        TurnTrace.objects.update_or_create(
            turn=ход,
            defaults={
                "profile_version_id": ход.profile_version_id,
                "model": поставщик.model,
                "stages": этапы.items,
                "handoff_reason": исход.handoff_reason,
                "total_latency_ms": этапы.total_ms,
            },
        )
    except Exception:  # noqa: BLE001 — журнал не вправе обрушить ход
        logger.exception("Ход %s: след не записан", ход.id)
