"""Проверка живьём: изоляция тенантов и журнал событий.

Запуск:
    docker compose run --rm backend python manage.py smoke

Команда создаёт две организации, затем пытается сделать всё то, что архитектура
обязана запрещать, и печатает результат каждой попытки. Это не тест, а именно
демонстрация: её можно показать руководителю и комиссии.

Данные остаются в базе. Повторный запуск создаёт новые организации с новыми
идентификаторами, поэтому запускать можно сколько угодно раз.
"""

from __future__ import annotations

import uuid

from django.core.management.base import BaseCommand
from django.db import transaction

from axon.core.events.models import (
    AggregateType,
    ConcurrencyError,
    EventLog,
    NewEvent,
    VersionGap,
    append,
    current_version,
    load,
)
from axon.core.tenancy import (
    TenantContextMissing,
    organization_scope,
    system_scope,
)
from axon.organizations.models import Organization

OK = "  ✔"
FAIL = "  ✘"


class Command(BaseCommand):
    help = "Демонстрация изоляции тенантов и журнала событий на живой базе"

    def handle(self, *args, **options) -> None:
        self.failures = 0
        suffix = uuid.uuid4().hex[:6]

        with system_scope():
            alpha = Organization.objects.create(
                name=f"Гостиница Альфа {suffix}",
                slug=f"alpha-{suffix}",
                widget_key=uuid.uuid4().hex,
            )
            beta = Organization.objects.create(
                name=f"Спортклуб Бета {suffix}",
                slug=f"beta-{suffix}",
                widget_key=uuid.uuid4().hex,
            )

        self.stdout.write(f"\nСозданы две организации: {alpha.name} и {beta.name}\n")

        dialog_alpha = uuid.uuid4()
        dialog_beta = uuid.uuid4()

        self._section("1. Журнал событий: обычная запись")
        with organization_scope(alpha.id):
            append(
                aggregate_type=AggregateType.DIALOG,
                aggregate_id=dialog_alpha,
                expected_version=0,
                events=[
                    NewEvent("dialog.opened", {"channel": "web"}, {"kind": "client"}),
                    NewEvent("message.received", {"text": "Здравствуйте"}, {"kind": "client"}),
                ],
            )
            version = current_version(dialog_alpha)
            self._check(version == 2, f"записано 2 события, версия агрегата = {version}")

        self._section("2. Чужой диалог не виден и не доступен на запись")
        with organization_scope(beta.id):
            seen = load(dialog_alpha)
            self._check(seen == [], f"чтение чужого диалога вернуло {len(seen)} событий")

            version_from_beta = current_version(dialog_alpha)
            self._check(
                version_from_beta == 0,
                f"версия чужого агрегата из другой компании = {version_from_beta} "
                f"(существование не раскрыто)",
            )

            append(
                aggregate_type=AggregateType.DIALOG,
                aggregate_id=dialog_alpha,
                expected_version=0,
                events=[NewEvent("dialog.opened", {}, {"kind": "client"})],
            )

        with organization_scope(alpha.id):
            after = current_version(dialog_alpha)
            self._check(
                after == 2,
                f"после попытки чужой записи версия у владельца осталась {after}",
            )

        self._section("3. Повтор события не создаёт второго действия")
        with organization_scope(alpha.id):
            try:
                append(
                    aggregate_type=AggregateType.DIALOG,
                    aggregate_id=dialog_alpha,
                    expected_version=1,
                    events=[NewEvent("message.received", {"text": "ещё раз"}, {})],
                )
                self._check(False, "повтор прошёл — это дефект")
            except VersionGap as exc:
                self._check(True, f"повтор отвергнут: {exc}")
            except ConcurrencyError as exc:
                self._check(True, f"повтор отвергнут: {exc}")

        self._section("4. Запись журнала нельзя изменить или удалить")
        with organization_scope(alpha.id):
            record = EventLog.objects.filter(aggregate_id=dialog_alpha).first()
            try:
                with transaction.atomic():
                    EventLog.objects.filter(pk=record.pk).update(event_type="подделка")
                self._check(False, "изменение прошло — это дефект")
            except NotImplementedError:
                self._check(True, "изменение отвергнуто набором записей")

            try:
                with transaction.atomic():
                    from django.db import connection

                    with connection.cursor() as cursor:
                        cursor.execute(
                            "UPDATE event_log SET event_type = 'подделка' WHERE id = %s",
                            [record.pk],
                        )
                self._check(False, "изменение напрямую в базе прошло — это дефект")
            except Exception as exc:  # noqa: BLE001 — показываем текст ошибки базы
                first_line = str(exc).strip().splitlines()[0]
                self._check(True, f"изменение напрямую в базе отвергнуто: {first_line}")

        self._section("5. Выборка без контекста организации падает громко")
        try:
            current_version(dialog_alpha)
            self._check(False, "выборка без контекста прошла — это дефект")
        except TenantContextMissing:
            self._check(True, "выборка без контекста организации отвергнута")

        self._section("6. Повышение доступа изнутри запроса невозможно")
        with organization_scope(alpha.id):
            try:
                with system_scope():
                    pass
                self._check(False, "system_scope внутри организации прошёл — это дефект")
            except RuntimeError as exc:
                self._check(True, f"отвергнуто: {str(exc).splitlines()[0]}")

        self.stdout.write("")
        if self.failures:
            self.stdout.write(self.style.ERROR(f"Провалено проверок: {self.failures}"))
            raise SystemExit(1)
        self.stdout.write(self.style.SUCCESS("Все проверки пройдены"))

    def _section(self, title: str) -> None:
        self.stdout.write(f"\n{title}")

    def _check(self, condition: bool, message: str) -> None:
        if condition:
            self.stdout.write(self.style.SUCCESS(f"{OK} {message}"))
        else:
            self.failures += 1
            self.stdout.write(self.style.ERROR(f"{FAIL} {message}"))
