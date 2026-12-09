"""Генератор тестовой базы (ТЗ 6.3.1).

Целевые объёмы: 10 000 клиентов, 20 000 заявок, 100 000 сообщений.

Данные пишутся **событиями**, а не прямо в проекции. Это дороже, но честнее: иначе
замер шёл бы по таблицам, которых в рабочей системе не бывает, и проверка
«проекция восстановима из журнала» на объёме так и осталась бы непроверенной.

Воспроизводимость обязательна по ТЗ 6.1: при одном и том же начальном значении
генератор даёт побайтово ту же базу, иначе независимые прогоны несравнимы.

    docker compose run --rm backend python manage.py generate_data
    docker compose run --rm backend python manage.py generate_data --requests 1000
"""

from __future__ import annotations

import random
import uuid
from datetime import timedelta

from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone

from axon.core.events.models import EventLog
from axon.core.tenancy import system_scope
from axon.organizations.models import Organization

CHUNK = 5_000

ROOM_TYPES = ["standard", "deluxe", "suite"]
STATUSES = ["in_progress", "waiting_client", "done", "cancelled"]
PHRASES = [
    "Здравствуйте, хочу уточнить свободные даты",
    "Подскажите стоимость",
    "А можно позже заехать",
    "Спасибо, подумаю",
    "Да, оформляйте",
    "Нужен счёт на оплату",
]


class Command(BaseCommand):
    help = "Наполнить базу событиями до объёмов ТЗ 6.3.1"

    def add_arguments(self, parser) -> None:
        parser.add_argument("--clients", type=int, default=10_000)
        parser.add_argument("--requests", type=int, default=20_000)
        parser.add_argument("--messages", type=int, default=100_000)
        parser.add_argument("--seed", type=int, default=20261209)
        parser.add_argument("--slug", type=str, default="loadtest")

    def handle(self, *args, **options) -> None:
        rng = random.Random(options["seed"])
        started = timezone.now()

        with system_scope():
            organization, _ = Organization.objects.get_or_create(
                slug=options["slug"],
                defaults={
                    "name": "Нагрузочный стенд",
                    "widget_key": uuid.uuid4().hex,
                },
            )
            existing = EventLog.objects.filter(organization=organization).count()
            if existing:
                self.stdout.write(
                    self.style.WARNING(
                        f"В организации {organization.slug} уже {existing} событий. "
                        f"Генератор добавит новые поверх: для чистого замера "
                        f"используйте другой --slug."
                    )
                )

            profile_version = uuid.uuid4()
            clients = [uuid.uuid4() for _ in range(options["clients"])]

            dialogs = self._dialogs(
                rng, organization, profile_version, clients, options["messages"]
            )
            self._requests(
                rng, organization, profile_version, dialogs, options["requests"]
            )

        elapsed = (timezone.now() - started).total_seconds()
        with system_scope():
            total = EventLog.objects.filter(organization=organization).count()
        self.stdout.write(
            self.style.SUCCESS(
                f"Готово за {elapsed:.1f} с. Событий в организации: {total}. "
                f"Следующий шаг: rebuild_projections"
            )
        )

    # ─────────────────────────── диалоги и сообщения ───────────────────────────

    def _dialogs(self, rng, organization, profile_version, clients, message_total):
        """Диалоги с сообщениями. Возвращает список идентификаторов диалогов."""
        base_time = timezone.now() - timedelta(days=90)
        dialogs: list[uuid.UUID] = []
        buffer: list[EventLog] = []
        written = 0

        index = 0
        while written < message_total:
            index += 1
            dialog_id = uuid.uuid4()
            dialogs.append(dialog_id)
            client = rng.choice(clients)
            moment = base_time + timedelta(minutes=index * 3)

            buffer.append(
                EventLog(
                    organization=organization,
                    aggregate_type="dialog",
                    aggregate_id=dialog_id,
                    version=1,
                    event_type="dialog.opened",
                    payload={
                        "client_id": str(client),
                        "profile_version_id": str(profile_version),
                        "channel": "web",
                    },
                    actor={"kind": "client"},
                )
            )
            # Длина переписки разная: короткие и длинные диалоги дают
            # реалистичный разброс, на котором индексы ведут себя иначе,
            # чем на равномерных данных.
            length = rng.choice([2, 4, 6, 10, 18])
            for step in range(length):
                buffer.append(
                    EventLog(
                        organization=organization,
                        aggregate_type="dialog",
                        aggregate_id=dialog_id,
                        version=2 + step,
                        event_type="message.received"
                        if step % 2 == 0
                        else "message.sent",
                        payload={
                            "message_id": str(uuid.uuid4()),
                            "text": rng.choice(PHRASES),
                            "author": "client" if step % 2 == 0 else "assistant",
                        },
                        actor={"kind": "client" if step % 2 == 0 else "assistant"},
                    )
                )
            written += length

            if len(buffer) >= CHUNK:
                self._flush(buffer)

        self._flush(buffer)
        self.stdout.write(f"диалогов: {len(dialogs)}, сообщений: {written}")
        return dialogs

    # ─────────────────────────── заявки ───────────────────────────

    def _requests(self, rng, organization, profile_version, dialogs, count):
        buffer: list[EventLog] = []
        for index in range(count):
            request_id = uuid.uuid4()
            dialog_id = rng.choice(dialogs) if dialogs else uuid.uuid4()
            version = 1
            buffer.append(
                EventLog(
                    organization=organization,
                    aggregate_type="request",
                    aggregate_id=request_id,
                    version=version,
                    event_type="request.created",
                    payload={
                        "dialog_id": str(dialog_id),
                        "profile_version_id": str(profile_version),
                        "fields": {
                            "check_in": f"2027-0{rng.randint(1, 9)}-"
                            f"{rng.randint(10, 28)}",
                            "nights": rng.randint(1, 14),
                            "guests": rng.randint(1, 4),
                            "room_type": rng.choice(ROOM_TYPES),
                        },
                    },
                    actor={"kind": "assistant"},
                )
            )
            # Часть заявок продвинулась по статусам: фильтр по статусу — первое,
            # чем пользуется сотрудник, и на однородных данных он не измерим.
            if rng.random() < 0.7:
                version += 1
                buffer.append(
                    EventLog(
                        organization=organization,
                        aggregate_type="request",
                        aggregate_id=request_id,
                        version=version,
                        event_type="request.status_changed",
                        payload={"from": "new", "to": rng.choice(STATUSES)},
                        actor={"kind": "staff"},
                    )
                )
            if len(buffer) >= CHUNK:
                self._flush(buffer)
        self._flush(buffer)
        self.stdout.write(f"заявок: {count}")

    # ─────────────────────────── запись ───────────────────────────

    @staticmethod
    def _flush(buffer: list[EventLog]) -> None:
        if not buffer:
            return
        with transaction.atomic():
            # Пишем напрямую, минуя append(): генератор не проверяет версии и
            # не вызывает подписчиков — проекции строятся отдельным шагом,
            # иначе наполнение шло бы часами.
            EventLog.objects.bulk_create(buffer, batch_size=1000)
        buffer.clear()
