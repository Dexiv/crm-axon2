"""Таблицы адаптера занятий: расписание, цены, записи (ТЗ роли R3, раздел 6.6).

Собственные данные второго адаптера. Устроены они иначе, чем у первого, и это
не случайность, а смысл второй реализации: если бы обе хранили одно и то же в
одинаковых таблицах, «работа через общие интерфейсы» (ТЗ 3.2.6) доказывалась бы
совпадением, а не интерфейсом.

Чем отличается предметная область:

* единица счёта — **занятие в конкретное время**, а не ночь. Поэтому расписание,
  а не остатки по дням: место на вторник 19:00 и место на среду 19:00 — разные
  места, и «свободно 3» без указания времени не значит ничего;
* есть **абонемент** — услуга без времени вовсе. У него нет ни слота, ни
  вместимости, и его наличие неизвестно по определению, а не из-за пробела в
  данных;
* **вместимость может быть неизвестна.** Пустое значение `capacity` — это «зал
  не ведёт учёт мест», и оно обязано доходить до проверки ответа как
  неизвестность (АИ-7), а не превращаться в ноль или в «свободно».

Время начала хранится в UTC. Наружу оно отдаётся в поясе профиля (АИ-9), и
преобразование делает адаптер: пояс — настройка организации, а не свойство
строки в таблице.
"""

from __future__ import annotations

import uuid

from django.db import models

from axon.core.tenancy import TenantModel

#: Совпадает с пределом кода в схеме профиля (К-1): код приходит именно оттуда.
CODE_LEN = 64


class Slot(TenantModel):
    """Занятие в расписании: когда, сколько длится и сколько мест."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    service_code = models.CharField(max_length=CODE_LEN)
    starts_at = models.DateTimeField()
    duration_min = models.PositiveSmallIntegerField()
    # Пусто означает «учёт мест не ведётся». Это НЕ ноль: ноль — «мест нет».
    capacity = models.PositiveSmallIntegerField(null=True, blank=True)
    booked = models.PositiveSmallIntegerField(default=0)

    class Meta(TenantModel.Meta):
        db_table = "sport_slots"
        ordering = ["starts_at", "service_code"]
        constraints = [
            *TenantModel.Meta.constraints,
            models.UniqueConstraint(
                fields=["organization", "service_code", "starts_at"],
                name="sport_slots_org_service_start_uq",
            ),
            models.CheckConstraint(
                # Условие проверяется только там, где вместимость известна:
                # неизвестной вместимости не с чем сравнивать.
                condition=models.Q(capacity__isnull=True)
                | models.Q(booked__lte=models.F("capacity")),
                name="sport_slots_booked_within_capacity",
            ),
        ]

    @property
    def free(self) -> int | None:
        return None if self.capacity is None else self.capacity - self.booked

    def __str__(self) -> str:
        return f"{self.service_code} {self.starts_at:%Y-%m-%d %H:%M}"


class Price(TenantModel):
    """Цена услуги. Запасной вариант — прайс-лист профиля (К-1, `pricing`)."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    service_code = models.CharField(max_length=CODE_LEN)
    amount_minor = models.BigIntegerField()
    currency = models.CharField(max_length=3)
    # Попадает в `source_ref` расчёта: по ней видно, по какой версии прейскуранта
    # названа сумма (ТЗ 6.1).
    revision = models.PositiveIntegerField(default=1)

    class Meta(TenantModel.Meta):
        db_table = "sport_prices"
        ordering = ["service_code"]
        constraints = [
            *TenantModel.Meta.constraints,
            models.UniqueConstraint(
                fields=["organization", "service_code"],
                name="sport_prices_org_service_uq",
            ),
            models.CheckConstraint(
                condition=models.Q(amount_minor__gte=0),
                name="sport_prices_amount_not_negative",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.service_code}: {self.amount_minor} {self.currency}"


class Booking(TenantModel):
    """Запись на занятие или заявка на абонемент."""

    class Kind(models.TextChoices):
        SESSION = "session", "Разовое занятие"
        MEMBERSHIP = "membership", "Абонемент"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    operation_ref = models.CharField(max_length=128)
    idempotency_key = models.CharField(max_length=128)
    kind = models.CharField(max_length=16, choices=Kind.choices)
    service_code = models.CharField(max_length=CODE_LEN)
    # Ссылка на слот — обычный внешний ключ: слот принадлежит тому же адаптеру и
    # той же организации, это не ссылка на чужой агрегат.
    slot = models.ForeignKey(
        Slot, on_delete=models.PROTECT, null=True, blank=True, related_name="bookings"
    )
    visits = models.PositiveSmallIntegerField(default=1)
    booking_state = models.CharField(max_length=32)
    amount_minor = models.BigIntegerField()
    currency = models.CharField(max_length=3)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta(TenantModel.Meta):
        db_table = "sport_bookings"
        ordering = ["-created_at"]
        constraints = [
            *TenantModel.Meta.constraints,
            models.UniqueConstraint(
                fields=["organization", "idempotency_key"],
                name="sport_bookings_org_key_uq",
            ),
            models.UniqueConstraint(
                fields=["organization", "operation_ref"],
                name="sport_bookings_org_ref_uq",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.operation_ref} ({self.booking_state})"
