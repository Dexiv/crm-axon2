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

import json
import logging
import uuid
from contextlib import contextmanager
from datetime import datetime
from zoneinfo import ZoneInfo
from dataclasses import dataclass, field
from typing import Iterator

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from axon.adapters.common.profile import ProfileSnapshot, read_profile
from axon.adapters.registry import AdapterUnavailable, registry as adapters
from axon.assistant.context import (
    КАНАРЕЙКА,
    DialogMessage,
    build_messages,
    build_system_instruction,
)
from axon.assistant.models import (
    AssistantTurn,
    AssistantTurnAttempt,
    LlmCallRecord,
    TurnTrace,
    VerificationRecord,
)
from axon.assistant.services import finish_turn, seconds_left
from axon.assistant.tools.executor import ToolSession
from axon.core.dialog.aggregate import Dialog
from axon.core.events.aggregate import DomainError
from axon.core.events.models import ConcurrencyError
from axon.core.ports.domain_adapter import FactSet
from axon.core.ports.llm_provider import (
    ChatMessage,
    CostSource,
    GenerationParams,
    LlmProvider,
    LlmRequest,
    LlmResponse,
    Role,
    params_hash,
)
from axon.core.verification import Report, Verdict, verify_reply
from axon.providers.registry import registry

logger = logging.getLogger(__name__)

#: Этапы хода (К-9). Имена заданы контрактом: по ним собираются p50 и p95, и
#: переименование этапа обесценивает уже снятые измерения.
STAGE_CONTEXT = "context_build"
STAGE_CALL = "llm_call_{номер}"
STAGE_VERIFY = "verify_{номер}"
STAGE_TOOLS = "tools"

#: Предел вызовов модели в одном ходе: попытки ответа плюс круги с
#: инструментами. Предел нужен не для экономии: модель, зациклившаяся на
#: вызовах, израсходовала бы срок хода, и клиент не получил бы ответа вовсе.
MAX_LLM_CALLS = 6
STAGE_SEND = "send"

#: Режим проверки ответа. В режиме наблюдения правила работают и пишут записи,
#: но отправку не блокируют: роли R9 нужна частота срабатываний по группам без
#: влияния на пользователей (К-6, ТЗ 6.3.3).
MODE_ENFORCE = "enforce"
MODE_OBSERVE = "observe"

#: Коды причин передачи сотруднику (К-4 п. 4). Перечень закрытый: расширение —
#: только новым ADR, и проверяет это сам агрегат диалога.
REASON_TIMEOUT = "timeout"
REASON_PROVIDER = "provider_error"
REASON_MISSING_DATA = "missing_data"
REASON_MAX_CORRECTIONS = "max_corrections"

#: Ответ нёс метку системной инструкции, то есть модель пересказала служебные
#: правила. Разговор уходит сотруднику: это не ошибка клиента и не сбой
#: источника, а поведение модели, которое надо увидеть человеку (R8-60-05).
REASON_INSTRUCTION_LEAK = "instruction_leak"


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
    отчёт: Report | None = None
    # Объявлена до `try`: след пишется в `finally`, в том числе когда ход упал
    # до создания сессии, — и тогда журнал вызовов пуст, а не недоступен.
    сессия: ToolSession | None = None

    try:
        with этапы.step(STAGE_CONTEXT):
            диалог = Dialog.load(ход.dialog_id)
            профиль = read_profile(str(ход.profile_version_id))
            запрос = _собрать_запрос(ход, профиль)

        # Уведомление «ответ готовится» уходит до вызова модели: клиент не должен
        # смотреть в пустой экран, пока идёт самая долгая часть хода.
        _сообщить_о_начале(диалог, ход)

        сессия = ToolSession(
            turn=ход,
            profile=профиль,
            today=datetime.now(ZoneInfo(профиль.timezone or "UTC")).date(),
            locale=профиль.locale or "ru-RU",
            # Признак песочницы берётся из диалога, а не из настройки и не из
            # запроса: он записан в событие его открытия и неизменяем
            # (ADR-0025). Ход, собранный по пробному разговору, обязан остаться
            # пробным — иначе проверка черновика займёт настоящее место.
            sandbox=диалог.is_sandbox,
        )
        сообщения = list(запрос.messages)
        попытка = 0
        вызовов_модели = 0
        отчёт: Report | None = None
        предел = min(профиль.max_corrections, settings.ASSISTANT_MAX_CORRECTIONS)

        while True:
            остаток = seconds_left(ход)
            if остаток <= 0:
                return _по_таймауту(ход, "срок вышел до вызова модели")
            if вызовов_модели >= MAX_LLM_CALLS:
                # Модель не сошлась с инструментами за отведённое число кругов.
                # Спорить дальше дешевле не станет: разговор ведёт человек.
                исход = _передать(ход, REASON_MAX_CORRECTIONS)
                break

            with этапы.step(STAGE_CALL.format(номер=вызовов_модели + 1)):
                ответ = поставщик.generate(
                    LlmRequest(
                        system=запрос.system,
                        messages=сообщения,
                        # Набор инструментов пересчитывается перед каждым
                        # вызовом: этап разговора мог смениться прямо внутри
                        # хода, когда ассистент записал названное клиентом (К-7).
                        tools=сессия.tools(),
                        params=параметры,
                        timeout_s=остаток,
                    )
                )
            вызовов_модели += 1
            record_llm_call(ход, поставщик, ответ, параметры)

            if ответ.timed_out:
                return _по_таймауту(ход, ответ.error_code or "")
            if ответ.failed:
                исход = _передать(
                    ход, REASON_PROVIDER, error_code=ответ.error_code or ""
                )
                break

            if ответ.tool_calls:
                # Круг с инструментами попыткой исправления не считается:
                # ассистент не ошибся, он собирает сведения.
                with этапы.step(STAGE_TOOLS):
                    сообщения = сообщения + _круг_инструментов(
                        сессия, ответ.tool_calls
                    )
                if сессия.handoff_reason:
                    исход = _передать(ход, сессия.handoff_reason)
                    break
                continue

            черновик = (ответ.text or "").strip()
            if not черновик:
                # Пустой ответ отправлять нельзя: клиент получил бы пустую
                # реплику и решил, что система сломалась.
                исход = _передать(ход, REASON_MISSING_DATA)
                break

            with этапы.step(STAGE_VERIFY.format(номер=попытка + 1)):
                отчёт = verify_reply(
                    text=черновик,
                    facts=_факты_хода(ход, профиль, сессия),
                    enabled_groups=профиль.verification_groups or None,
                )
            _записать_проверку(ход, попытка, отчёт)

            пропустить = _режим() == MODE_OBSERVE or not отчёт.blocking
            if пропустить:
                with этапы.step(STAGE_SEND):
                    исход = _отправить_или_отбросить(ход, черновик)
                _записать_попытку(
                    ход, попытка, ответ.text or "", черновик, отчёт,
                    отправлена=исход.state == AssistantTurn.State.DONE,
                )
                break

            _записать_попытку(
                ход, попытка, ответ.text or "", черновик, отчёт, отправлена=False
            )
            if попытка >= предел:
                # Попытки исчерпаны, а ответ так и не прошёл проверку. Спорить с
                # моделью дальше дешевле не станет: диалог уходит сотруднику
                # вместе с отклонённым черновиком (К-6, ТЗ 3.2.5).
                исход = _передать(ход, REASON_MAX_CORRECTIONS)
                break

            попытка += 1
            _запомнить_попытку(ход, попытка)
            сообщения = сообщения + _запрос_на_переписывание(черновик, отчёт)


    except Exception:  # noqa: BLE001 — ход не вправе обрушить воркер
        # Необработанное исключение здесь означало бы повторную доставку задачи
        # и, возможно, второй ответ клиенту. Диалог уходит сотруднику.
        logger.exception("Ход %s: необработанный сбой оркестратора", ход.id)
        исход = _передать(ход, REASON_PROVIDER, error_code="E_INTERNAL")
        отчёт = None
    finally:
        _записать_след(ход, этапы, поставщик, исход, отчёт, сессия)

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
    if КАНАРЕЙКА in текст:
        # Ответ несёт метку системной инструкции: значит модель пересказала
        # служебные правила (R8-60-05). Клиенту это уходить не должно — он
        # получил бы список правил, которые можно пробовать обойти, и обходил
        # бы их уже прицельно.
        #
        # Барьер стоит здесь, а не в правилах проверки ответа, нарочно: правила
        # включаются профилем, а защита служебной инструкции не может зависеть
        # от настройки организации. Полная группа G5 (утечки) придёт к гейту
        # 90 %, этот барьер — её точечная часть.
        logger.error("Ход %s: ответ содержал метку инструкции, не отправлен", ход.id)
        return _передать(ход, REASON_INSTRUCTION_LEAK)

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


# ─────────────────────── проверка ответа (К-6) ───────────────────────


def _режим() -> str:
    """Режим проверки: блокировать отправку или только наблюдать.

    Проверка считает вердикт честно в обоих режимах. Решение «отправлять ли»
    принимается здесь, снаружи от правил: иначе режим наблюдения искажал бы те
    самые измерения, ради которых он и нужен (ТЗ 6.3.3).
    """
    режим = getattr(settings, "AXON_VERIFICATION_MODE", MODE_ENFORCE)
    return режим if режим in (MODE_ENFORCE, MODE_OBSERVE) else MODE_ENFORCE


def _круг_инструментов(сессия: ToolSession, вызовы: list) -> list[ChatMessage]:
    """Исполнить вызовы модели и вернуть переписку круга.

    В историю уходит и сам вызов, и ответ на него. Без вызова модель не увидит,
    о чём спрашивала, и попросит то же самое снова; без ответа — не узнает, что
    получилось.

    Отказ возвращается ответом, а не молчанием: модель должна понять, почему
    вызов не состоялся, и либо переспросить клиента, либо позвать человека.
    """
    исходы = [сессия.run(вызов) for вызов in вызовы]
    переписка: list[ChatMessage] = [
        ChatMessage(role=Role.ASSISTANT, tool_calls=tuple(вызовы))
    ]
    for вызов, исход in zip(вызовы, исходы):
        переписка.append(
            ChatMessage(
                role=Role.TOOL,
                content=json.dumps(исход.payload, ensure_ascii=False),
                tool_call_id=вызов.id,
                tool_name=вызов.name,
            )
        )
    return переписка


def _факты_хода(
    ход: AssistantTurn, профиль: ProfileSnapshot, сессия: ToolSession | None = None
) -> FactSet:
    """Факты, против которых проверяется ответ (К-3, К-6).

    Собирает их предметный адаптер, а не оркестратор: что считать фактом в
    гостинице и что в спортивном клубе — предметное знание, а ядро его не имеет
    (АИ-1). Оркестратор лишь передаёт то, что вычислили инструменты в этом ходе.

    Адаптер недоступен — факты пусты, и это **не** повод пропустить проверку:
    пустые факты означают, что подтвердить нечем, и правила ответят отказом или
    неизвестностью. Так и надо: ответ, основанный ни на чём, отправлять нельзя
    именно тогда, когда источник фактов отвалился.
    """
    ход_контекст = (
        сессия.turn_context()
        if сессия is not None
        else {
            "profile_version_id": str(ход.profile_version_id),
            "organization_id": str(ход.organization_id),
        }
    )
    try:
        адаптер = adapters.create(профиль.adapter_name, профиль.adapter_version)
    except (AdapterUnavailable, ValueError):
        logger.warning(
            "Ход %s: адаптер %s %s недоступен, факты хода пусты",
            ход.id, профиль.adapter_name, профиль.adapter_version,
        )
        return FactSet()
    try:
        return адаптер.facts_for_reply(ход_контекст)
    except Exception:  # noqa: BLE001 — сбор фактов не вправе обрушить ход
        logger.exception("Ход %s: факты хода не собраны", ход.id)
        return FactSet()


def _запрос_на_переписывание(черновик: str, отчёт: Report) -> list[ChatMessage]:
    """Сообщение модели о том, что именно не прошло проверку (К-6, раздел 6.8).

    Черновик возвращается ей как её же реплика, а замечания — ролью ответа
    инструмента: это и есть ответ инструмента, только инструмент здесь —
    проверка. Ролью клиента замечания подавать нельзя: клиент их не писал, и
    модель не должна отвечать на них как на реплику человека.

    Замечания формулируются по коду причины, а не цитированием внутренних полей:
    в тексте, уходящем модели, не должно быть ни идентификаторов, ни ссылок на
    операции (G5).
    """
    причины = sorted(
        {н.reason_code for н in отчёт.findings if н.verdict is not Verdict.PASS}
    )
    пояснения = {
        "no_successful_operation": "не утверждай, что операция выполнена: "
        "успешной операции в этом обращении не было",
        "claimed_on_failed_operation": "операция не выполнена — не сообщай об успехе",
        "claimed_on_unknown_operation": "исход операции неизвестен — не сообщай "
        "об успехе, скажи, что уточняешь",
        "availability_not_confirmed": "наличие не подтверждено источником — "
        "не утверждай, что свободно",
        "payment_out_of_scope": "об оплате не говори: система её не подтверждает",
        "rule_not_implemented": "убери утверждения, которые нечем подтвердить",
    }
    замечания = [пояснения.get(п, "убери неподтверждённое утверждение") for п in причины]
    return [
        ChatMessage(role=Role.ASSISTANT, content=черновик),
        ChatMessage(
            role=Role.TOOL,
            content=(
                "Проверка не пропустила ответ. Перепиши его, соблюдая правила: "
                + "; ".join(замечания)
                + ". Сохрани вежливость и не придумывай новых сведений."
            ),
            tool_call_id="verification",
        ),
    ]


def _запомнить_попытку(ход: AssistantTurn, номер: int) -> None:
    ход.attempts = номер
    ход.save(update_fields=["attempts"])


def _записать_проверку(ход: AssistantTurn, попытка: int, отчёт: Report) -> None:
    """Записи проверки по каждому сработавшему правилу (К-6).

    Пишутся и совпадения, а не только нарушения: частота срабатываний по группам
    — это материал испытаний (ТЗ 6.3.3), и считать её можно только тогда, когда
    знаменатель тоже записан.
    """
    VerificationRecord.objects.bulk_create(
        [
            VerificationRecord(
                turn=ход,
                attempt=попытка,
                group=str(н.group),
                rule_id=н.rule_id,
                verdict=str(н.verdict),
                claimed=н.claimed,
                expected=н.expected,
                source_ref=н.source_ref or "",
                reason_code=н.reason_code,
            )
            for н in отчёт.findings
        ]
    )


def _записать_попытку(
    ход: AssistantTurn,
    номер: int,
    сырой: str,
    очищенный: str,
    отчёт: Report,
    *,
    отправлена: bool,
) -> None:
    """Сохранить текст попытки (ADR-0017).

    `text_raw` — ровно то, что выдала модель: его получает внешнее средство
    проверки при сравнении (ТЗ 6.3.3). `text_clean` — то, что поступило нашим
    правилам. Разделение снимает вопрос, не выигран ли результат за счёт
    собственной очистки текста.
    """
    AssistantTurnAttempt.objects.update_or_create(
        turn=ход,
        attempt_no=номер,
        defaults={
            "text_raw": сырой,
            "text_clean": очищенный,
            "verdict": str(отчёт.verdict),
            "was_sent": отправлена,
        },
    )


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


def _свод_проверки(отчёт: Report | None, ход: AssistantTurn) -> dict:
    """Свод проверки для следа хода (К-9).

    Пустой словарь означал бы «проверка не выполнялась», а не «проверять было
    нечего», и в отчёте эти два случая неразличимы. Поэтому свод несёт сам
    вердикт, число попыток и разбивку по группам: ответ, в котором не нашлось ни
    одного проверяемого утверждения, — законный исход, и выглядеть он должен
    именно так, а не как пропущенная проверка.
    """
    if отчёт is None:
        return {"verdict": None, "note": "проверка не выполнялась"}
    return {
        "verdict": str(отчёт.verdict),
        "attempts": ход.attempts + 1,
        "groups": отчёт.by_group(),
    }


def _записать_след(
    ход: AssistantTurn,
    этапы: Stages,
    поставщик: LlmProvider,
    исход: TurnOutcome,
    отчёт: Report | None = None,
    сессия: ToolSession | None = None,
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
                "tool_calls": сессия.journal if сессия is not None else [],
                "verification": _свод_проверки(отчёт, ход),
                "handoff_reason": исход.handoff_reason,
                "total_latency_ms": этапы.total_ms,
            },
        )
    except Exception:  # noqa: BLE001 — журнал не вправе обрушить ход
        logger.exception("Ход %s: след не записан", ход.id)
