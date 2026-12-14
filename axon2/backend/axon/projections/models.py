"""Модели чтения (ADR-0005).

Проекция заводится только вместе с экраном, который её использует, и обязана
восстанавливаться из журнала с нуля. Второе проверяется автотестом на каждом гейте:
проекция, которую нельзя пересобрать, перестаёт быть проекцией и становится вторым
источником истины — ровно тем, чего событийная модель и должна избегать.

Здесь две проекции под два экрана гейта 30 %: список заявок и список диалогов.
Больше пока не заводим.

Состав полей продиктован ТЗ 3.1.2: статус, ответственный, время изменений и значения
полей профиля, а также поиск и фильтрация по ним.
"""

from __future__ import annotations

from django.db import models

from axon.core.tenancy import TenantModel


class RequestListItem(TenantModel):
    """Строка списка заявок."""

    # Идентификатор агрегата, а не первичный ключ: он уникален только внутри
    # организации, потому что журнал допускает одинаковые идентификаторы у
    # разных тенантов. Первичный ключ суррогатный.
    aggregate_id = models.UUIDField()
    dialog_id = models.UUIDField(null=True, blank=True)
    profile_version_id = models.UUIDField(null=True, blank=True)

    status = models.CharField(max_length=32)
    assignee_id = models.UUIDField(null=True, blank=True)

    # Значения полей профиля. Хранятся как есть: состав полей задаёт профиль,
    # и колонки под них в проекции завести невозможно (АИ-1, АИ-2).
    fields = models.JSONField(default=dict)

    # Номер заявки, видимый человеку. Сквозной в пределах организации.
    number = models.PositiveIntegerField()

    created_at = models.DateTimeField()
    updated_at = models.DateTimeField()

    # Версия агрегата, на которой построена строка. Нужна для проверки
    # восстановимости и для отладки расхождений.
    source_version = models.PositiveIntegerField(default=0)

    class Meta(TenantModel.Meta):
        abstract = False
        db_table = "proj_request_list"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "aggregate_id"], name="proj_request_org_agg_uq"
            ),
            models.UniqueConstraint(
                fields=["organization", "number"], name="proj_request_org_number_uq"
            ),
        ]
        indexes = [
            # Основной порядок списка: свежие сверху, в пределах организации.
            models.Index(
                fields=["organization", "-created_at"], name="proj_req_org_created_ix"
            ),
            # Фильтр по статусу — первое, чем пользуется сотрудник.
            models.Index(
                fields=["organization", "status", "-created_at"],
                name="proj_req_org_status_ix",
            ),
            # «Мои заявки»: частичный индекс, потому что без ответственного
            # заявок заметная доля, и в этот индекс они не нужны.
            models.Index(
                fields=["organization", "assignee_id", "-created_at"],
                name="proj_req_org_assignee_ix",
                condition=models.Q(assignee_id__isnull=False),
            ),
        ]

    def __str__(self) -> str:
        return f"Заявка №{self.number} ({self.status})"


class DialogListItem(TenantModel):
    """Строка списка диалогов рабочего места сотрудника."""

    # См. пояснение выше: идентификатор агрегата не может быть первичным ключом.
    aggregate_id = models.UUIDField()
    client_id = models.UUIDField(null=True, blank=True)
    profile_version_id = models.UUIDField(null=True, blank=True)
    channel = models.CharField(max_length=32, blank=True)

    # Пробный разговор администратора по снимку черновика (К-2 п. 6, ADR-0025).
    # В списке рабочего места и в отчётности такие диалоги не участвуют: это не
    # обращения клиентов, и считать их означало бы мерить не работу, а отладку.
    is_sandbox = models.BooleanField(default=False)

    assigned_to_human = models.UUIDField(null=True, blank=True)
    handoff_reason = models.CharField(max_length=32, blank=True)
    closed = models.BooleanField(default=False)

    message_count = models.PositiveIntegerField(default=0)
    last_message_at = models.DateTimeField(null=True, blank=True)
    # Срез последнего сообщения для списка. Полный текст живёт в журнале.
    last_message_preview = models.CharField(max_length=200, blank=True)

    created_at = models.DateTimeField()
    updated_at = models.DateTimeField()
    source_version = models.PositiveIntegerField(default=0)

    class Meta(TenantModel.Meta):
        abstract = False
        db_table = "proj_dialog_list"
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "aggregate_id"], name="proj_dialog_org_agg_uq"
            )
        ]
        indexes = [
            models.Index(
                fields=["organization", "-last_message_at"],
                name="proj_dlg_org_last_ix",
            ),
            # Очередь без сотрудника — то, что разбирают в первую очередь.
            models.Index(
                fields=["organization", "-last_message_at"],
                name="proj_dlg_org_free_ix",
                condition=models.Q(assigned_to_human__isnull=True, closed=False),
            ),
        ]

    def __str__(self) -> str:
        return f"Диалог {self.id} ({self.message_count} сообщений)"


class ProjectionState(models.Model):
    """Позиция, до которой проекции построены.

    Нужна для пересборки и для проверки, что проекция не отстала. Не тенантная:
    журнал общий, и позиция в нём тоже.
    """

    name = models.CharField(max_length=64, primary_key=True)
    last_event_id = models.BigIntegerField(default=0)
    rebuilt_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "proj_state"
