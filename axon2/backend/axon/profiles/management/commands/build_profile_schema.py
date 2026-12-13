"""Сборка файла схемы профиля (задача R3-30-02).

Схема собирается кодом и выгружается в файл, который отдаётся фронтенду для
построения форм. Второй, «фронтовой», копии схемы не существует (К-1), поэтому
файл обязан перегенерироваться байт в байт — иначе каждая сборка показывала бы
различия, и тест дрейфа превратился бы в шум.

Ключ `--check` ничего не пишет: он проверяет, что файл в репозитории совпадает с
тем, что собирает код, и возвращает ненулевой код, если нет. Это для сборки.
"""

from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from axon.core.profile import schema_builder


def schema_path() -> Path:
    """Где лежит файл схемы: `backend/schema/<имя>`.

    Путь знает приложение, а не ядро: ядру файловая система недоступна (АИ-4).
    """
    return Path(settings.BASE_DIR) / "schema" / schema_builder.file_name()


class Command(BaseCommand):
    help = "Собрать schema/profile.v1_0.schema.json из кода (К-1)"

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--check",
            action="store_true",
            help="не писать файл, а проверить совпадение с собранным",
        )

    def handle(self, *args, **options) -> None:
        путь = schema_path()
        собрано = schema_builder.dump()

        if options["check"]:
            if not путь.exists():
                raise CommandError(f"Файла схемы нет: {путь}")
            if путь.read_text(encoding="utf-8") != собрано:
                raise CommandError(
                    f"Файл схемы разошёлся со сборщиком: {путь}. "
                    f"Перегенерируйте командой без --check."
                )
            self.stdout.write(self.style.SUCCESS(f"Схема совпадает: {путь}"))
            return

        путь.parent.mkdir(parents=True, exist_ok=True)
        было = путь.read_text(encoding="utf-8") if путь.exists() else None
        путь.write_text(собрано, encoding="utf-8")
        состояние = "без изменений" if было == собрано else "обновлена"
        self.stdout.write(
            self.style.SUCCESS(f"Схема {состояние}: {путь} ({len(собрано.encode())} байт)")
        )
