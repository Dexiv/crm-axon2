"""Таблицы адаптера размещения: тарифы, остатки, брони (ТЗ роли R3, раздел 6.5).

Это **собственные** данные адаптера, а не данные CRM. Заявки, диалоги, сообщения
и карточки клиентов ему недоступны — запрет проверяется контрактом зависимостей
пакетов. Здесь лежит только то, что в реальной гостинице живёт в её системе
управления: по какой цене и что свободно.

Таблицы тенантные (АИ-10): у каждой строки есть организация, выборка идёт
менеджером с подстановкой тенанта, а на уровне базы стоит построчная защита.
Без этого один адаптер обслуживал бы все организации из общей кучи — а он как
раз и должен обслуживать каждую из её собственных данных.

Почему суммы целым числом в минимальных единицах — АИ-8: двоичная дробь не
хранит `0.1` точно, и на счёте за тридцать ночей ошибка превращается в реальные
деньги.

Почему остатки по дням, а не «сколько всего свободно»: номер, свободный в
понедельник и занятый во вторник, нельзя продать на две ночи. Хранить остаток
периодом значило бы подтверждать наличие, которого нет, а это прямое нарушение
АИ-13 — только с более дорогой ценой ошибки, потому что клиенту уже сказали «да».

ОТСУТСТВИЕ СТРОКИ ОСТАТКА ЗНАЧИТ «НЕИЗВЕСТНО», а не «нет мест». Эти два ответа
различаются по всей цепочке: неизвестность доходит до проверки ответа как `None`,
и ассистент не вправе ни обещать, ни отказывать — заявку подтверждает сотрудник.
"""

from __future__ import annotations

import uuid

from django.db import models

from axon.core.tenancy import TenantModel

#: Предел строки кода услуги. Совпадает с пределом кода в схеме профиля (К-1):
#: сюда код приходит именно оттуда, и второй предел разошёлся бы с первым.
CODE_LEN = 64


class Rate(TenantModel):
    """Тариф: сколько стоит ночь в категории размещения в заданный период."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    service_code = models.CharField(max_length=CODE_LEN)
    period_start = models.DateField()
    # Конец периода включительно: так его понимает человек, заполняющий
    # прейскурант, и так он написан в прейскуранте на стойке.
    period_end = models.DateField()
    amount_minor = models.BigIntegerField()
    currency = models.CharField(max_length=3)
    # Ревизия таблицы тарифов. Попадает в `source_ref` расчёта: по ней потом
    # видно, по какой версии прейскуранта названа цена (ТЗ 6.1).
    revision = models.PositiveIntegerField(default=1)

    class Meta(TenantModel.Meta):
        db_table = "hotel_rates"
        ordering = ["service_code", "period_start"]
        constraints = [
            *TenantModel.Meta.constraints,
            models.UniqueConstraint(
                fields=["organization", "service_code", "period_start"],
                name="hotel_rates_org_service_start_uq",
            ),
            models.CheckConstraint(
                condition=models.Q(period_end__gte=models.F("period_start")),
                name="hotel_rates_period_ordered",
            ),
            models.CheckConstraint(
                condition=models.Q(amount_minor__gte=0),
                name="hotel_rates_amount_not_negative",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.service_code}: {self.amount_minor} {self.currency}"


class Inventory(TenantModel):
    """Остаток на дату: сколько единиц всего и сколько уже занято."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    service_code = models.CharField(max_length=CODE_LEN)
    date = models.DateField()
    units_total = models.PositiveIntegerField()
    units_taken = models.PositiveIntegerField(default=0)

    class Meta(TenantModel.Meta):
        db_table = "hotel_inventory"
        ordering = ["service_code", "date"]
        constraints = [
            *TenantModel.Meta.constraints,
            models.UniqueConstraint(
                fields=["organization", "service_code", "date"],
                name="hotel_inventory_org_service_date_uq",
            ),
            models.CheckConstraint(
                condition=models.Q(units_taken__lte=models.F("units_total")),
                name="hotel_inventory_taken_within_total",
            ),
        ]

    @property
    def free(self) -> int:
        return self.units_total - self.units_taken

    def __str__(self) -> str:
        return f"{self.service_code} {self.date}: свободно {self.free}"


class Booking(TenantModel):
    """Запись о брони. Ключ идемпотентности хранится вместе с ней.

    Ключ лежит здесь, а не только в общей таблице ключей (К-8), по одной
    причине: повтор обязан вернуть **ту же** запись, а не просто «уже
    обработано». Для этого запись надо найти по ключу, и искать её должен сам
    адаптер — он единственный знает, что считать той же бронью.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    operation_ref = models.CharField(max_length=128)
    idempotency_key = models.CharField(max_length=128)
    service_code = models.CharField(max_length=CODE_LEN)
    check_in = models.DateField()
    check_out = models.DateField()
    guests = models.PositiveSmallIntegerField(default=1)
    booking_state = models.CharField(max_length=32)
    amount_minor = models.BigIntegerField()
    currency = models.CharField(max_length=3)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta(TenantModel.Meta):
        db_table = "hotel_bookings"
        ordering = ["-created_at"]
        constraints = [
            *TenantModel.Meta.constraints,
            models.UniqueConstraint(
                fields=["organization", "idempotency_key"],
                name="hotel_bookings_org_key_uq",
            ),
            models.UniqueConstraint(
                fields=["organization", "operation_ref"],
                name="hotel_bookings_org_ref_uq",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.operation_ref} ({self.booking_state})"
