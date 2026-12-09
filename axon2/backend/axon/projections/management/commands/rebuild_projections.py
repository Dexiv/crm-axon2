"""Пересборка проекций из журнала событий (ADR-0005).

Проекция, которую нельзя пересобрать, перестаёт быть проекцией и становится
вторым источником истины. Поэтому пересборка — не аварийный инструмент, а
обычная операция, которая обязана работать на каждом гейте.
"""

from django.core.management.base import BaseCommand

from axon.core.tenancy import system_scope
from axon.projections.projector import rebuild


class Command(BaseCommand):
    help = "Пересобрать модели чтения из журнала событий"

    def handle(self, *args, **options) -> None:
        with system_scope():
            result = rebuild()
        for key, value in result.items():
            self.stdout.write(f"{key}: {value}")
        self.stdout.write(self.style.SUCCESS("Проекции пересобраны"))
