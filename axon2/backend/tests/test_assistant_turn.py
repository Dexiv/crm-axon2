"""Жизненный цикл хода ассистента: очередь, сроки, отбрасывание (К-4).

Здесь проверяются три критерия гейта 60 % и один инвариант:

* **60.7** — ни один HTTP-обработчик не вызывает модель. Проверяется не только
  линтером: обработчик зовут по-настоящему, подложив поставщика, который при
  вызове падает. Линтер видит импорты, тест — исполнение;
* **60.8** — при задержке модели 70 с ход завершается как `timeout`, уведомление
  уходит клиенту, повторного действия нет;
* **60.11** — расход пишется как измеренный либо как неизвестный; нулей вместо
  неизвестного нет (АИ-11). Запрет стоит и в базе, что здесь тоже проверяется;
* **АИ-5, К-4 п. 3** — поздний результат не отправляется: если диалог за время
  хода перехватил сотрудник, ответ уходит в журнал, а не клиенту.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.db import IntegrityError, transaction
from django.utils import timezone

from axon.assistant.models import AssistantTurn, LlmCallRecord, TurnTrace
from axon.assistant.orchestrator import conduct, expire_turn
from axon.assistant.services import TurnNotRunnable, claim_turn, enqueue_turn
from axon.core.dialog.aggregate import Dialog
from axon.core.events.models import load as load_events
from axon.core.ports.llm_provider import CostSource, LlmProvider, LlmResponse, Usage
from axon.core.tenancy import organization_scope
from axon.providers.fake.provider import FakePlan, FakeProvider, FakeStep
from axon.workers.watchdog import sweep_deadlines

pytestmark = pytest.mark.django_db

ТЕКСТ_КЛИЕНТА = "Есть свободные номера на выходные?"

#: Ответ, проходящий проверку: он ничего не утверждает о наличии и о
#: выполненных операциях, а спрашивает недостающее. Прежний вариант
#: («Свободен стандартный номер») проверку не прошёл — и правильно не прошёл:
#: фактов о наличии в ходе нет, значит утверждать нечего (АИ-13).
ОТВЕТ_МОДЕЛИ = "Уточните, пожалуйста, даты заезда и выезда."

#: Ответ с обещанием, которого нечем подтвердить. На нём проверяется цикл
#: исправления и режим наблюдения.
ОТВЕТ_С_ОБЕЩАНИЕМ = "Забронировано, ждём вас."


class ПоставщикКоторыйНеДолженБытьВызван(LlmProvider):
    """Падает при любом обращении.

    Нужен проверке критерия 60.7: обещание «обработчик запроса не вызывает
    модель» проверяется исполнением, а не только графом импортов.
    """

    name = "запрещённый"
    model = "нет"

    def generate(self, req):  # noqa: D102 — поведение описано в докстринге класса
        raise AssertionError(
            "Поставщик модели вызван из синхронного пути. Все вызовы модели "
            "обязаны идти через очередь (АИ-3, критерий 60.7)"
        )


def заглушка(*шаги: FakeStep) -> FakeProvider:
    return FakeProvider(FakePlan(steps=шаги), sleep=lambda _: None)


@pytest.fixture
def ход(world):
    """Диалог с сообщением клиента и поставленный на него ход.

    Контекст организации фикстура **не удерживает**: сторожевая задача работает
    поверх организаций, и внутри уже установленного контекста системная область
    запрещена — справедливо запрещена. Каждый тест входит в контекст сам.
    """
    with organization_scope(str(world.a.org.id)):
        диалог = Dialog.new()
        диалог.open(
            client_id=world.a.client_card_id,
            profile_version_id=world.a.profile_version_id,
            channel="web",
        )
        сообщение = диалог.receive_message(text=ТЕКСТ_КЛИЕНТА)
        диалог.commit()

        запись = enqueue_turn(
            dialog_id=диалог.id,
            inbound_message_id=сообщение,
            profile_version_id=world.a.profile_version_id,
        )
    return запись


def события(dialog_id) -> list[str]:
    return [з.event_type for з in load_events(Dialog.aggregate_type, dialog_id)]


# ─────────────────────── постановка в очередь (К-4 п. 1) ───────────────────────


def test_повтор_доставки_не_создаёт_второго_хода(world, ход):
    """Повтор события в очереди — норма, а не исключение (ТЗ 3.2.3).

    Второй ход на одно входящее сообщение означал бы второй ответ клиенту и,
    возможно, вторую предметную операцию.
    """
    with organization_scope(str(world.a.org.id)):
        повторы = [
            enqueue_turn(
                dialog_id=ход.dialog_id,
                inbound_message_id=ход.inbound_message_id,
                profile_version_id=ход.profile_version_id,
            )
            for _ in range(5)
        ]
        assert {п.id for п in повторы} == {ход.id}
        assert AssistantTurn.objects.count() == 1


def test_второй_ход_на_то_же_сообщение_отвергается_базой(world, ход):
    """Защита стоит в индексе, а не только в коде: путей постановки больше одного."""
    with organization_scope(str(world.a.org.id)):
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                AssistantTurn.objects.create(
                    dialog_id=ход.dialog_id,
                    inbound_message_id=ход.inbound_message_id,
                    profile_version_id=ход.profile_version_id,
                    deadline_at=timezone.now(),
                )


def test_ход_закреплён_за_версией_профиля_диалога(world, ход):
    """АИ-6: ход идёт на той версии, на которой начат диалог."""
    assert str(ход.profile_version_id) == str(world.a.profile_version_id)


def test_ход_нельзя_поставить_с_чужой_версией_профиля(world, ход):
    """Чужая версия означала бы разговор по чужой настройке (журнал Р-24)."""
    from axon.core.references import UnknownReference

    with organization_scope(str(world.a.org.id)):
        with pytest.raises(UnknownReference):
            enqueue_turn(
                dialog_id=ход.dialog_id,
                inbound_message_id=uuid.uuid4(),
                profile_version_id=world.b.profile_version_id,
            )


def test_повторное_исполнение_одного_хода_отвергается(world, ход):
    """Задача подтверждается после работы, поэтому доставляется и дважды."""
    with organization_scope(str(world.a.org.id)):
        claim_turn(ход.id)
        with pytest.raises(TurnNotRunnable):
            claim_turn(ход.id)


# ─────────────────────── обычный ход ───────────────────────


def test_ход_доводит_ответ_до_клиента(world, ход):
    with organization_scope(str(world.a.org.id)):
        исполняемый = claim_turn(ход.id)

        исход = conduct(исполняемый, provider=заглушка(FakeStep(text=ОТВЕТ_МОДЕЛИ)))

        assert исход.state == AssistantTurn.State.DONE
        assert исход.outbound_message_id is not None
        история = события(ход.dialog_id)
        assert "assistant.working" in история, "клиент не узнал, что ответ готовится"
        assert история.count("message.sent") == 1
        # Ответ лежит в журнале диалога, а не только в памяти хода.
        тексты = [
            з.payload.get("text")
            for з in load_events(Dialog.aggregate_type, ход.dialog_id)
            if з.event_type == "message.sent"
        ]
        assert тексты == [ОТВЕТ_МОДЕЛИ]


def test_след_хода_содержит_этапы_и_время(world, ход):
    """К-9: по следу собираются p50 и p95 отдельно для CRM и для модели."""
    with organization_scope(str(world.a.org.id)):
        conduct(claim_turn(ход.id), provider=заглушка(FakeStep(text=ОТВЕТ_МОДЕЛИ)))

        след = TurnTrace.objects.get(turn_id=ход.id)
        имена = [э["name"] for э in след.stages]
        assert имена == ["context_build", "llm_call_1", "verify_1", "send"]
        # Свод несёт вердикт и число попыток, а не только разбивку по группам:
        # пустая разбивка означает «проверять было нечего», и отличать её от
        # «проверка не выполнялась» отчёт обязан (К-9).
        assert след.verification["verdict"] == "pass"
        assert след.verification["attempts"] == 1
        assert след.verification["groups"] == {}
        assert all("started_at" in э and "finished_at" in э for э in след.stages)
        assert след.profile_version_id == ход.profile_version_id


# ─────────────────────── срок 60 с (критерий 60.8) ───────────────────────


def test_задержка_модели_в_семьдесят_секунд_даёт_таймаут(world, ход):
    """Критерий 60.8: ход завершается как `timeout`, клиент уведомлён, повторного
    действия нет.

    Семьдесят секунд здесь не ждутся: заглушка спит переданной функцией, и это
    единственный способ проверить срок, не потратив на тест минуту с лишним.
    """
    with organization_scope(str(world.a.org.id)):
        исход = conduct(claim_turn(ход.id), provider=заглушка(FakeStep(delay_s=70.0)))

        assert исход.state == AssistantTurn.State.TIMEOUT
        assert исход.handoff_reason == "timeout"

        история = события(ход.dialog_id)
        assert "assistant.timeout" in история, "клиент не уведомлён о задержке"
        assert "dialog.handoff" in история, "диалог не передан сотруднику"
        assert "message.sent" not in история, (
            "после таймаута ответ всё-таки отправлен: это и есть повторное действие"
        )

        ход.refresh_from_db()
        assert ход.state == AssistantTurn.State.TIMEOUT
        assert ход.outbound_message_id is None


def test_уведомление_о_задержке_приходит_в_пределах_пяти_секунд(world, ход):
    """ТЗ 3.4.2: уведомление не позднее 5 с после срабатывания лимита."""
    with organization_scope(str(world.a.org.id)):
        исполняемый = claim_turn(ход.id)
        сработал_лимит = timezone.now()
        conduct(исполняемый, provider=заглушка(FakeStep(delay_s=70.0)))

        уведомления = [
            з
            for з in load_events(Dialog.aggregate_type, ход.dialog_id)
            if з.event_type == "assistant.timeout"
        ]
        assert len(уведомления) == 1
        задержка = (уведомления[0].occurred_at - сработал_лимит).total_seconds()
        assert задержка < 5, f"уведомление ушло через {задержка:.1f} с после лимита"


def test_исчерпанный_бюджет_не_доходит_до_модели(world, ход):
    """Остаток бюджета — не формальность: вызов, которому не хватает времени,
    делать незачем, а тратить на него деньги — тем более."""
    with organization_scope(str(world.a.org.id)):
        исполняемый = claim_turn(ход.id)
        исполняемый.deadline_at = timezone.now() - timedelta(seconds=1)
        исполняемый.save(update_fields=["deadline_at"])

        исход = conduct(исполняемый, provider=ПоставщикКоторыйНеДолженБытьВызван())

        assert исход.state == AssistantTurn.State.TIMEOUT
        assert LlmCallRecord.objects.count() == 0


def test_сторож_закрывает_зависший_ход(world, ход):
    """Воркер мог упасть между этапами: без сторожа ход остался бы «в работе»
    навсегда, а клиент — без ответа и без уведомления."""
    with organization_scope(str(world.a.org.id)):
        claim_turn(ход.id)
        AssistantTurn.objects.filter(pk=ход.id).update(
            deadline_at=timezone.now() - timedelta(seconds=1)
        )

    assert sweep_deadlines() == 1

    with organization_scope(str(world.a.org.id)):
        ход.refresh_from_db()
        assert ход.state == AssistantTurn.State.TIMEOUT
        assert "assistant.timeout" in события(ход.dialog_id)
        # Повторный проход ничего не трогает: закрытый ход закрыт.
        assert expire_turn(ход.id) is False


# ─────────────────────── поздний результат (К-4 п. 3) ───────────────────────


def test_перехваченный_диалог_не_получает_ответа_ассистента(world, ход):
    """К-5 п. 3: после перехвата автоответы прекращаются.

    Перехват случается между вызовом модели и отправкой — то есть в тот
    единственный момент, когда его труднее всего заметить. Два голоса в одном
    разговоре хуже молчания: клиент не поймёт, с кем говорит.
    """
    with organization_scope(str(world.a.org.id)):
        исполняемый = claim_turn(ход.id)

        перехват = Dialog.load(ход.dialog_id)
        перехват.take_over(user_id=str(world.a.staff.id))
        перехват.commit()

        исход = conduct(исполняемый, provider=заглушка(FakeStep(text=ОТВЕТ_МОДЕЛИ)))

        assert исход.state == AssistantTurn.State.DISCARDED
        assert "message.sent" not in события(ход.dialog_id)
        ход.refresh_from_db()
        assert ход.outbound_message_id is None


def test_отброшенный_ход_остаётся_в_журнале(world, ход):
    """Запись остаётся: иначе отчёт о надёжности показал бы сплошной успех."""
    with organization_scope(str(world.a.org.id)):
        исполняемый = claim_turn(ход.id)
        AssistantTurn.objects.filter(pk=ход.id).update(
            state=AssistantTurn.State.TIMEOUT
        )

        исход = conduct(исполняемый, provider=заглушка(FakeStep(text=ОТВЕТ_МОДЕЛИ)))

        assert исход.state == AssistantTurn.State.DISCARDED
        assert TurnTrace.objects.filter(turn_id=ход.id).exists()


# ─────────────────────── сбой поставщика (АИ-14) ───────────────────────


def test_сбой_модели_передаёт_диалог_сотруднику(world, ход):
    from axon.providers import errors

    with organization_scope(str(world.a.org.id)):
        исход = conduct(
            claim_turn(ход.id),
            provider=заглушка(FakeStep(error_code=errors.MODEL_SERVER_ERROR)),
        )

        assert исход.state == AssistantTurn.State.FAILED
        assert исход.handoff_reason == "provider_error"
        assert исход.error_code == errors.MODEL_SERVER_ERROR
        assert "dialog.handoff" in события(ход.dialog_id)
        assert "message.sent" not in события(ход.dialog_id)


def test_пустой_ответ_модели_не_отправляется(world, ход):
    """Пустая реплика выглядит для клиента как поломка системы."""
    with organization_scope(str(world.a.org.id)):
        исход = conduct(claim_turn(ход.id), provider=заглушка(FakeStep(text="   ")))
        assert исход.handoff_reason == "missing_data"
        assert "message.sent" not in события(ход.dialog_id)


# ─────────────────────── телеметрия (критерий 60.11) ───────────────────────


def test_неизвестный_расход_записан_как_неизвестный(world, ход):
    """АИ-11: ноль вместо неизвестного превращает смету прогонов в выдумку."""
    with organization_scope(str(world.a.org.id)):
        conduct(claim_turn(ход.id), provider=заглушка(FakeStep(text=ОТВЕТ_МОДЕЛИ)))

        запись = LlmCallRecord.objects.get()
        assert запись.cost_source == LlmCallRecord.CostSource.UNKNOWN
        assert запись.cost_amount_minor is None
        assert запись.cost_currency == ""
        assert запись.params_hash, "без отпечатка параметров прогон невоспроизводим"
        assert запись.provider and запись.model


def test_измеренный_расход_записан_полностью(world, ход):
    расход = Usage(
        prompt_tokens=150,
        completion_tokens=40,
        cost_amount_minor=27,
        cost_currency="KGS",
        cost_source=CostSource.MEASURED,
    )
    with organization_scope(str(world.a.org.id)):
        conduct(
            claim_turn(ход.id),
            provider=заглушка(FakeStep(text=ОТВЕТ_МОДЕЛИ, usage=расход)),
        )

        запись = LlmCallRecord.objects.get()
        assert запись.cost_amount_minor == 27
        assert запись.cost_currency == "KGS"
        assert запись.prompt_tokens == 150


def test_база_не_принимает_ноль_вместо_неизвестного_расхода(world, ход):
    """Вторая преграда АИ-11: ограничение базы ловит любой путь записи,
    включая прямой SQL в выгрузке."""
    with organization_scope(str(world.a.org.id)):
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                LlmCallRecord.objects.create(
                    turn=ход,
                    provider="п",
                    model="м",
                    params_hash="х",
                    cost_amount_minor=0,
                    cost_currency="KGS",
                    cost_source=LlmCallRecord.CostSource.UNKNOWN,
                    latency_ms=10,
                )


def test_неудавшийся_вызов_тоже_попадает_в_журнал(world, ход):
    """Прогон, в котором модель не ответила, — такой же материал для отчёта."""
    from axon.providers import errors

    with organization_scope(str(world.a.org.id)):
        conduct(
            claim_turn(ход.id),
            provider=заглушка(FakeStep(error_code=errors.MODEL_RATE_LIMIT)),
        )
        запись = LlmCallRecord.objects.get()
        assert запись.error_code == errors.MODEL_RATE_LIMIT


# ─────────────────── критерий 60.7: модель только через очередь ───────────────────


def test_обработчик_запроса_не_вызывает_модель(world, make_client, monkeypatch):
    """Критерий 60.7, проверенный исполнением, а не только линтером.

    Поставщик подменён на падающий при любом обращении. Если бы обработчик звал
    модель — синхронно или через «быстрый путь», — тест упал бы здесь.
    """
    import axon.assistant.orchestrator as оркестратор

    monkeypatch.setattr(
        оркестратор, "select_provider", lambda: ПоставщикКоторыйНеДолженБытьВызван()
    )

    клиент = make_client()
    открытие = клиент.post(
        "/api/chat/session",
        {"widget_key": world.a.org.widget_key},
        format="json",
    )
    assert открытие.status_code == 201, открытие.content

    отправка = клиент.post(
        "/api/chat/messages", {"text": ТЕКСТ_КЛИЕНТА}, format="json"
    )

    assert отправка.status_code == 202
    assert отправка.json()["turn_id"], "ход не поставлен в очередь"
    with organization_scope(str(world.a.org.id)):
        # Ход стоит в очереди и не исполнен: его исполнит воркер, а не запрос.
        assert AssistantTurn.objects.get().state == AssistantTurn.State.QUEUED
        assert LlmCallRecord.objects.count() == 0


def test_задача_воркера_проводит_ход_целиком(world, ход):
    """Сквозной путь: задача → исполнение → ответ в канал (задача R4-30-01).

    Задача вызывается напрямую, без брокера: проверяется сам путь, а не доставка.
    Поставщик берётся из настройки — по умолчанию заглушка, и это тоже часть
    проверки: замена поставщика настройкой обязана работать (ТЗ 3.2.2).
    """
    from axon.workers.assistant import run_turn

    состояние = run_turn(str(ход.id), str(world.a.org.id))

    assert состояние == AssistantTurn.State.DONE
    with organization_scope(str(world.a.org.id)):
        assert "message.sent" in события(ход.dialog_id)
        записи = list(LlmCallRecord.objects.all())
        assert записи, "вызов модели обязан попасть в журнал (К-9)"
        assert {з.provider for з in записи} == {"fake"}, (
            "по умолчанию обязана работать заглушка: случайный запуск не должен "
            "ни стоить денег, ни ходить в сеть"
        )
        # Числа вызовов проверка не фиксирует нарочно: с появлением инструментов
        # (К-7) ход законно делает их несколько — круг за вызовом инструмента,
        # и ещё по кругу на каждое исправление. Запиши мы сюда единицу, тест
        # падал бы от любой правки сценария, ничего не проверяя по существу.


def test_повторная_доставка_задачи_безвредна(world, ход):
    """Подтверждение выполнения стоит после работы, поэтому повтор — норма."""
    from axon.workers.assistant import run_turn

    первый = run_turn(str(ход.id), str(world.a.org.id))
    второй = run_turn(str(ход.id), str(world.a.org.id))

    assert первый == AssistantTurn.State.DONE
    assert второй == "skipped"
    with organization_scope(str(world.a.org.id)):
        assert события(ход.dialog_id).count("message.sent") == 1


# ─────────────── проверка ответа и цикл исправления (К-6) ───────────────


def test_непрошедший_проверку_ответ_переписывается_дважды_и_уходит_сотруднику(
    world, ход
):
    """К-6 и ТЗ 3.2.5: не более двух исправлений, затем передача сотруднику.

    Модель трижды обещает бронь, которой не было. Система трижды не пропускает
    ответ и отдаёт диалог человеку — вместо того чтобы отправить обещание,
    которое никто не сможет выполнить. Это и есть предмет защиты работы в
    действии.
    """
    from axon.assistant.models import AssistantTurnAttempt, VerificationRecord

    with organization_scope(str(world.a.org.id)):
        исход = conduct(
            claim_turn(ход.id),
            provider=заглушка(FakeStep(text=ОТВЕТ_С_ОБЕЩАНИЕМ)),
        )

        assert исход.state == AssistantTurn.State.FAILED
        assert исход.handoff_reason == "max_corrections"
        assert "message.sent" not in события(ход.dialog_id), (
            "обещание, которого нечем подтвердить, всё-таки ушло клиенту"
        )
        assert "dialog.handoff" in события(ход.dialog_id)

        # Три вызова модели: черновик и два исправления, не больше (К-6).
        assert LlmCallRecord.objects.count() == 3
        попытки = list(
            AssistantTurnAttempt.objects.filter(turn=ход).order_by("attempt_no")
        )
        assert [п.attempt_no for п in попытки] == [0, 1, 2]
        assert all(not п.was_sent for п in попытки)
        assert all(п.verdict == "fail" for п in попытки)

        # Записи проверки есть по каждой попытке: без знаменателя частоту
        # срабатываний не посчитать (ТЗ 6.3.3).
        записи = VerificationRecord.objects.filter(turn=ход)
        assert записи.count() >= 3
        assert set(записи.values_list("attempt", flat=True)) == {0, 1, 2}
        assert set(записи.values_list("group", flat=True)) == {"G4"}


def test_исправленный_ответ_отправляется(world, ход):
    """Цикл исправления работает в обе стороны: исправился — отправляем."""
    from axon.assistant.models import AssistantTurnAttempt

    with organization_scope(str(world.a.org.id)):
        исход = conduct(
            claim_turn(ход.id),
            provider=заглушка(
                FakeStep(text=ОТВЕТ_С_ОБЕЩАНИЕМ),
                FakeStep(text=ОТВЕТ_МОДЕЛИ),
            ),
        )

        assert исход.state == AssistantTurn.State.DONE
        assert LlmCallRecord.objects.count() == 2
        попытки = {
            п.attempt_no: п.was_sent
            for п in AssistantTurnAttempt.objects.filter(turn=ход)
        }
        assert попытки == {0: False, 1: True}
        ход.refresh_from_db()
        assert ход.attempts == 1


def test_в_режиме_наблюдения_ответ_уходит_но_записи_создаются(
    world, ход, settings
):
    """Режим `observe` (К-6): правила работают, но отправку не блокируют.

    Нужен роли R9: частоту срабатываний по группам надо измерить, не влияя на
    пользователей. Проверка при этом считает вердикт честно — иначе режим
    наблюдения искажал бы те самые измерения, ради которых он и нужен.
    """
    from axon.assistant.models import VerificationRecord

    settings.AXON_VERIFICATION_MODE = "observe"

    with organization_scope(str(world.a.org.id)):
        исход = conduct(
            claim_turn(ход.id),
            provider=заглушка(FakeStep(text=ОТВЕТ_С_ОБЕЩАНИЕМ)),
        )

        assert исход.state == AssistantTurn.State.DONE, "в наблюдении ответ не ушёл"
        assert "message.sent" in события(ход.dialog_id)
        # Вердикт записан настоящий, а не подогнанный под режим.
        записи = VerificationRecord.objects.filter(turn=ход)
        assert записи.count() >= 1
        assert "fail" in set(записи.values_list("verdict", flat=True))
        # Переписывать не просили: вызов модели был один.
        assert LlmCallRecord.objects.count() == 1


def test_запись_проверки_несёт_обе_стороны_сравнения(world, ход):
    """Без них журнал отвечает «не сошлось» и не даёт ни разобрать случай, ни
    возразить проверке — а возражать ей сотрудник должен иметь возможность."""
    from axon.assistant.models import VerificationRecord

    with organization_scope(str(world.a.org.id)):
        conduct(
            claim_turn(ход.id),
            provider=заглушка(FakeStep(text=ОТВЕТ_С_ОБЕЩАНИЕМ)),
        )

        запись = VerificationRecord.objects.filter(verdict="fail").first()
        assert запись is not None
        assert запись.claimed.get("text"), "не записано, что утверждал текст"
        assert "statuses" in запись.expected, "не записано, что говорит источник"
        assert запись.reason_code == "no_successful_operation"


def test_текст_попытки_хранится_в_двух_видах(world, ход):
    """ADR-0017: внешнее средство проверки обязано получить ровно то, что выдала
    модель, — иначе сравнение выиграно за счёт нашей же очистки текста."""
    from axon.assistant.models import AssistantTurnAttempt

    сырой = "  Забронировано, ждём вас.  "
    with organization_scope(str(world.a.org.id)):
        conduct(claim_turn(ход.id), provider=заглушка(FakeStep(text=сырой)))

        попытка = AssistantTurnAttempt.objects.filter(attempt_no=0).get()
        assert попытка.text_raw == сырой
        assert попытка.text_clean == сырой.strip()


def test_ход_идёт_на_версии_профиля_диалога_а_не_на_текущей(world, ход):
    """Критерий 60.3 и инвариант АИ-6: диалог, начатый на версии N, доигрывается
    на версии N — и после публикации N+1, и после отката.

    Иначе переписка, уже состоявшаяся, задним числом велась бы по другим ценам и
    другому ассортименту: клиенту обещано одно, а в журнале — другое.
    """
    from axon.adapters.hotel import testkit as hotel_testkit
    from axon.adapters.registry import registry as adapters
    from axon.assistant.models import TurnTrace
    from axon.profiles.services import publish, rollback_to

    with organization_scope(str(world.a.org.id)):
        # Версия, на которой начат диалог, — та, что в фикстуре стенда.
        начальная = ход.profile_version_id

        следующая = publish(hotel_testkit.profile(), catalog=adapters)
        assert следующая.id != начальная, "контроль не пройден: версия не сменилась"

        conduct(claim_turn(ход.id), provider=заглушка(FakeStep(text=ОТВЕТ_МОДЕЛИ)))

        след = TurnTrace.objects.get(turn_id=ход.id)
        assert след.profile_version_id == начальная, (
            "ход пошёл по текущей версии профиля вместо версии диалога (АИ-6)"
        )

        # И после отката закрепление не меняется: откат — это новая версия, а не
        # переписывание истории (К-2 п. 3).
        rollback_to(следующая.number, catalog=adapters)
        ход.refresh_from_db()
        assert ход.profile_version_id == начальная
