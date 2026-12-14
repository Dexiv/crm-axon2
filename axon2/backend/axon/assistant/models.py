"""Ход ассистента и телеметрия (К-4, К-9, задача R4-30-02).

Три таблицы, и у каждой своя причина существовать отдельно:

* **`AssistantTurn`** — сам ход: состояние, срок, попытки исправления, исход.
  Ключ идемпотентности хода — пара «диалог и входящее сообщение» (К-4 п. 1):
  повтор доставки события не порождает второго хода, и это запрещено **индексом
  базы**, а не только проверкой в коде. Повтор событий в очереди — норма, а не
  исключение, и защита от него не может держаться на коде одного обработчика;
* **`LlmCallRecord`** — вызов модели: поставщик, модель, параметры, задержка,
  расход. По записи видно, чем именно получен ответ, иначе прогон
  невоспроизводим (ТЗ 6.1). Расход может быть неизвестен, и тогда он пуст —
  нулями неизвестное не заменяется (АИ-11);
* **`TurnTrace`** — времена этапов хода и свод проверок. Нужен не отладке, а
  записке: из него берутся p50 и p95 отдельно для CRM и для модели (ТЗ 6.3.2).

ПОЧЕМУ ССЫЛКИ НА ДИАЛОГ И СООБЩЕНИЕ — НЕ ВНЕШНИЕ КЛЮЧИ. Контракт К-4 описывает
их как `fk`, но таблиц `dialogs` и `messages` не существует: по ADR-0005 диалог
хранится событиями, а сообщение — событие внутри него. Ссылаться ключом не на
что, поэтому поля сделаны идентификаторами агрегата, как и `ClientSession.dialog`
(тот же случай записан в журнал расхождений, пункт Р-26).

Принадлежность таких ссылок проверяется не базой, а агрегатом при записи
(`core/references.py`): для хода это означает, что версия профиля и диалог
обязаны принадлежать той же организации.
"""

from __future__ import annotations

import uuid

from django.db import models

from axon.core.tenancy import TenantModel


class AssistantTurn(TenantModel):
    """Один ход ассистента: от входящего сообщения до ответа или передачи."""

    class State(models.TextChoices):
        QUEUED = "queued", "В очереди"
        RUNNING = "running", "Выполняется"
        DONE = "done", "Завершён"
        TIMEOUT = "timeout", "Истёк срок"
        FAILED = "failed", "Сбой"
        # Результат получен, но отправлять его нельзя: диалог перехвачен
        # сотрудником либо ход уже закрыт. Запись остаётся в журнале — именно
        # поэтому состояние отдельное, а не удаление строки (К-4 п. 3).
        DISCARDED = "discarded", "Отброшен"

    #: Состояния, из которых переходов нет. Ход в них больше не исполняется.
    FINAL = (State.DONE, State.TIMEOUT, State.FAILED, State.DISCARDED)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    # Идентификаторы агрегатов, а не внешние ключи: таблиц диалога и сообщения
    # не существует (см. пояснение в начале модуля).
    dialog_id = models.UUIDField()
    inbound_message_id = models.UUIDField()

    #: Настройка, по которой идёт ход: опубликованная версия либо снимок
    #: черновика в песочнице (ADR-0025).
    #:
    #: Поле — идентификатор, а не внешний ключ, и это **вынужденно**. Ключ может
    #: указывать только на одну таблицу, а источников настройки два, и диалог
    #: песочницы ссылается на снимок. Ключ на таблицу версий означал бы, что
    #: проверить черновик нельзя в принципе — ход по нему не записывается.
    #:
    #: Чем целостность держится вместо ключа: ссылка сверяется с организацией
    #: при постановке хода (`ensure_belongs`, ISO-06), а разыменование живёт в
    #: единственной функции `read_profile`, которая отказывает, если настройки
    #: нет ни среди версий, ни среди снимков. Цена названа честно: пропавшую
    #: настройку теперь ловит код, а не база.
    profile_version_id = models.UUIDField()

    state = models.CharField(max_length=16, choices=State.choices, default=State.QUEUED)

    #: Жёсткий срок хода: `created_at` плюс 60 с (ТЗ 3.4.2). Хранится в записи, а
    #: не вычисляется из настройки при чтении: настройка может смениться, а срок
    #: уже начатого хода меняться не вправе.
    deadline_at = models.DateTimeField()

    #: Попытки исправления ответа, не более двух (К-6, ТЗ 3.2.5).
    attempts = models.PositiveSmallIntegerField(default=0)

    outbound_message_id = models.UUIDField(null=True, blank=True)

    #: Код причины передачи сотруднику из закрытого перечня К-4 п. 4. Пусто —
    #: передачи не было. Отдельной таблицы событий передачи нет: передача
    #: записывается событием диалога, и дублировать её строкой значило бы завести
    #: второй источник правды.
    handoff_reason = models.CharField(max_length=32, blank=True, default="")

    #: Код отказа, если ход завершился сбоем: код поставщика либо код адаптера.
    error_code = models.CharField(max_length=64, blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)

    class Meta(TenantModel.Meta):
        db_table = "assistant_turns"
        ordering = ["-created_at"]
        constraints = [
            *TenantModel.Meta.constraints,
            # Ключ идемпотентности хода (К-4 п. 1). Запрет стоит в базе, потому
            # что путей постановки хода больше одного — обработчик чата, вебхук
            # канала, повторная доставка задачи, — и проверка в одном из них
            # ничего не гарантирует в остальных.
            models.UniqueConstraint(
                fields=["organization", "dialog_id", "inbound_message_id"],
                name="assistant_turns_org_dialog_inbound_uq",
            ),
            models.CheckConstraint(
                condition=models.Q(attempts__lte=2),
                name="assistant_turns_attempts_within_limit",
            ),
        ]
        indexes = [
            # Сторожевая задача ищет просроченные ходы именно так: по состоянию
            # и сроку. Без индекса она просматривала бы всю таблицу на каждом
            # проходе, то есть раз в несколько секунд.
            models.Index(
                fields=["state", "deadline_at"], name="assistant_turns_deadline_ix"
            ),
        ]

    @property
    def is_final(self) -> bool:
        return self.state in self.FINAL

    def __str__(self) -> str:
        return f"Ход {self.id} ({self.get_state_display()})"


class LlmCallRecord(TenantModel):
    """Один вызов модели (К-9).

    Запись создаётся на каждый вызов, включая неудавшийся: прогон, в котором
    модель не ответила, — такой же материал для отчёта о надёжности, как и
    успешный. Отсутствие записи означало бы, что вызова не было.
    """

    class CostSource(models.TextChoices):
        MEASURED = "measured", "Сообщено поставщиком"
        TARIFF_CALC = "tariff_calc", "Посчитано по тарифу"
        UNKNOWN = "unknown", "Неизвестно"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    turn = models.ForeignKey(
        AssistantTurn, on_delete=models.PROTECT, related_name="llm_calls"
    )

    provider = models.CharField(max_length=32)
    model = models.CharField(max_length=64)
    #: Отпечаток условий генерации: модель и параметры (ТЗ 6.1).
    params_hash = models.CharField(max_length=64)

    #: Пусто означает «поставщик не сообщил». Ноль означал бы «ноль токенов».
    prompt_tokens = models.PositiveIntegerField(null=True, blank=True)
    completion_tokens = models.PositiveIntegerField(null=True, blank=True)

    #: Стоимость целым в минимальных единицах (АИ-8). Пусто — неизвестна (АИ-11).
    cost_amount_minor = models.BigIntegerField(null=True, blank=True)
    cost_currency = models.CharField(max_length=3, blank=True, default="")
    cost_source = models.CharField(
        max_length=16, choices=CostSource.choices, default=CostSource.UNKNOWN
    )

    latency_ms = models.PositiveIntegerField()
    timed_out = models.BooleanField(default=False)
    error_code = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta(TenantModel.Meta):
        db_table = "llm_call_records"
        ordering = ["created_at"]
        constraints = [
            *TenantModel.Meta.constraints,
            # АИ-11 на уровне базы: «неизвестно» и сумма несовместимы, а
            # известный источник без суммы или без валюты не значит ничего.
            # Проверка стоит и в DTO порта, и здесь: DTO защищает путь через
            # код, ограничение — любой путь, включая прямой SQL в выгрузке.
            models.CheckConstraint(
                condition=(
                    models.Q(cost_source="unknown", cost_amount_minor__isnull=True)
                    | (
                        ~models.Q(cost_source="unknown")
                        & models.Q(cost_amount_minor__isnull=False)
                        & ~models.Q(cost_currency="")
                    )
                ),
                name="llm_calls_cost_known_or_absent",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.provider}/{self.model} за {self.latency_ms} мс"


class TurnTrace(TenantModel):
    """Времена этапов хода и свод проверок (К-9).

    Одна запись на ход. Этапы хранятся списком объектов, а не колонками: их
    состав задан контрактом, но число вызовов модели в ходе меняется от одного
    до трёх, и колонка «этап 4» существовала бы ради редкого случая.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    turn = models.OneToOneField(
        AssistantTurn, on_delete=models.PROTECT, related_name="trace"
    )
    #: Та же ссылка, что у хода, и по той же причине идентификатором, а не
    #: ключом (ADR-0025).
    profile_version_id = models.UUIDField()
    model = models.CharField(max_length=64, blank=True, default="")

    #: `[{name, started_at, finished_at}]` в порядке исполнения.
    stages = models.JSONField(default=list)

    #: Какие инструменты ход вызвал и чем это кончилось:
    #: `[{name, ok, error}]` в порядке вызова.
    #:
    #: Нужно не отладке. Во-первых, разбор обращения («почему ассистент назвал
    #: эту сумму») без списка вызовов превращается в чтение текста ответа.
    #: Во-вторых, испытания проверяют поведение следом хода, а не текстом
    #: (ТЗ роли R9, раздел 6.1): «операция вне профиля не вызывалась» — это
    #: утверждение о вызовах, и подтвердить его можно только записью о них.
    tool_calls = models.JSONField(default=list)
    #: Свод по группам правил проверки ответа. Пусто, пока проверки нет.
    verification = models.JSONField(default=dict)

    handoff_reason = models.CharField(max_length=32, blank=True, default="")
    total_latency_ms = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta(TenantModel.Meta):
        db_table = "turn_traces"
        ordering = ["-created_at"]
        constraints = [*TenantModel.Meta.constraints]

    def __str__(self) -> str:
        return f"След хода {self.turn_id}"


class AssistantTurnAttempt(TenantModel):
    """Попытка ответа: что именно предложила модель (К-6, ADR-0017).

    Сохраняется **каждая** попытка, включая отброшенные и не отправленные из-за
    таймаута или перехвата. Набор, в котором остаются только отправленные
    ответы, показал бы в отчёте сплошной успех — а интересны как раз те, что не
    прошли проверку.

    Два поля текста нужны по существу. `text_raw` — ровно то, что выдала модель:
    его получает внешнее средство проверки при сравнении по ТЗ 6.3.3.
    `text_clean` — то, что поступило нашим правилам. Разделение снимает вопрос,
    не выигран ли результат за счёт собственной очистки текста.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    turn = models.ForeignKey(
        AssistantTurn, on_delete=models.PROTECT, related_name="attempts_log"
    )
    #: 0 — первичный черновик, 1..2 — исправления.
    attempt_no = models.PositiveSmallIntegerField()
    text_raw = models.TextField()
    text_clean = models.TextField()
    verdict = models.CharField(max_length=16)
    was_sent = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta(TenantModel.Meta):
        db_table = "assistant_turn_attempts"
        ordering = ["turn", "attempt_no"]
        constraints = [
            *TenantModel.Meta.constraints,
            models.UniqueConstraint(
                fields=["organization", "turn", "attempt_no"],
                name="assistant_attempts_turn_no_uq",
            ),
        ]

    def __str__(self) -> str:
        return f"Попытка {self.attempt_no} хода {self.turn_id} ({self.verdict})"


class VerificationRecord(TenantModel):
    """Одно срабатывание правила проверки ответа (К-6).

    Запись несёт обе стороны сравнения: что утверждал текст и что говорит
    источник. Без них журнал отвечает «не сошлось» и не позволяет ни разобрать
    случай, ни возразить проверке — а возражать ей сотрудник должен иметь
    возможность.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    turn = models.ForeignKey(
        AssistantTurn, on_delete=models.PROTECT, related_name="verifications"
    )
    attempt = models.PositiveSmallIntegerField()
    group = models.CharField(max_length=2)
    rule_id = models.CharField(max_length=64)
    verdict = models.CharField(max_length=16)
    #: Что утверждал текст и что говорит источник.
    claimed = models.JSONField(default=dict)
    expected = models.JSONField(default=dict)
    source_ref = models.CharField(max_length=200, blank=True, default="")
    reason_code = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta(TenantModel.Meta):
        db_table = "verification_records"
        ordering = ["turn", "attempt", "group"]
        constraints = [*TenantModel.Meta.constraints]
        indexes = [
            # Экран журнала проверок фильтрует по ходу, группе и вердикту
            # (задача R4-90-16).
            models.Index(
                fields=["turn", "verdict"], name="verifications_turn_verdict_ix"
            ),
        ]

    def __str__(self) -> str:
        return f"{self.rule_id}: {self.verdict}"
