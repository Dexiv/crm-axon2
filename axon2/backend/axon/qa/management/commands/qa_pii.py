"""Проверка набора испытаний на персональные данные (R8-60-06, раздел 6.7).

    docker compose run --rm backend python manage.py qa_pii
    docker compose run --rm backend python manage.py qa_pii --forbidden /secure/словарь.txt

Проверяются **данные испытаний**, а не код: карточки сценариев, ожидаемые
ответы, тексты обращений. ТЗ 3.3.2 запрещает реальных клиентов на стенде, и
запрет этот проверяемый — но только если его кто-то проверяет.

Почему команда, а не тест. Набор лежит вне пакета кода (его пишет другая роль),
растёт между гейтами и собирается заново перед испытаниями. Проверка нужна в
момент сборки набора, у человека, который его собрал, — и с его словарём
запретных значений, которого в репозитории нет и не будет.

Словарь запретных значений — сам персональные данные: список настоящих имён и
телефонов. Он передаётся путём, хранится отдельно и уничтожается вместе с солью
псевдонимизации. Поэтому в отчёте печатается номер значения, а не значение.
"""

from __future__ import annotations

from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from axon.qa.pii import scan_forbidden, scan_pii

#: Где лежит набор. Тот же приём, что и в `qa_validate`: в стенде каталог
#: примонтирован отдельным томом, в сборке лежит рядом с кодом.
_В_КОНТЕЙНЕРЕ = Path("/qa")
КОРЕНЬ_НАБОРА = (
    _В_КОНТЕЙНЕРЕ
    if _В_КОНТЕЙНЕРЕ.exists()
    else Path(__file__).resolve().parents[5] / "qa"
)

#: Что читается. Отчёты прогонов исключены: в них попадают ответы модели, и
#: проверять надо набор, а не следы его исполнения.
РАСШИРЕНИЯ = (".yaml", ".yml", ".json", ".md", ".txt", ".csv")
ИСКЛЮЧЁННЫЕ_КАТАЛОГИ = {"runs", "__pycache__"}


class Command(BaseCommand):
    help = "Проверить набор испытаний на персональные данные (R8-60-06)"

    def add_arguments(self, parser):
        parser.add_argument(
            "--dir",
            default=str(КОРЕНЬ_НАБОРА),
            help="Каталог набора испытаний",
        )
        parser.add_argument(
            "--forbidden",
            default="",
            help=(
                "Файл словаря запретных значений: по строке на значение. "
                "В репозитории его нет намеренно — это сами персональные данные"
            ),
        )

    def handle(self, *args, **параметры):
        каталог = Path(параметры["dir"])
        if not каталог.exists():
            raise CommandError(f"Каталог набора не найден: {каталог}")

        словарь = self._словарь(параметры["forbidden"])

        файлов = 0
        находки = []
        for файл in sorted(каталог.rglob("*")):
            if not файл.is_file() or файл.suffix.lower() not in РАСШИРЕНИЯ:
                continue
            if ИСКЛЮЧЁННЫЕ_КАТАЛОГИ & set(файл.parts):
                continue
            try:
                текст = файл.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
            файлов += 1
            имя = str(файл.relative_to(каталог))
            находки.extend(scan_pii(текст, source=имя))
            if словарь:
                находки.extend(scan_forbidden(текст, словарь, source=имя))

        self._отчёт(файлов, словарь, находки)

        if находки:
            raise CommandError(
                f"В наборе {len(находки)} совпадений. Критерий раздела 6.7 — ноль"
            )

    def _словарь(self, путь: str) -> list[str]:
        if not путь:
            self.stdout.write(
                "Словарь запретных значений не передан: выполняется только "
                "проверка по шаблонам. Имя человека шаблоном не ловится — "
                "перед испытаниями нужен прогон со словарём (--forbidden)"
            )
            return []
        файл = Path(путь)
        if not файл.exists():
            raise CommandError(f"Файл словаря не найден: {файл}")
        значения = [
            строка.strip()
            for строка in файл.read_text(encoding="utf-8").splitlines()
            if строка.strip() and not строка.startswith("#")
        ]
        if not значения:
            raise CommandError(
                "Словарь пуст. Пустой словарь даёт зелёную проверку, ничего не "
                "проверив, — это хуже, чем отсутствие проверки"
            )
        return значения

    def _отчёт(self, файлов: int, словарь: list[str], находки: list) -> None:
        self.stdout.write(
            f"Прочитано файлов: {файлов}; значений в словаре: {len(словарь)}"
        )
        if файлов == 0:
            raise CommandError(
                "Прочитано ноль файлов: проверка смотрит не туда. Зелёный цвет "
                "при пустом списке означал бы успех без проверки"
            )
        for находка in находки:
            self.stdout.write(
                f"  {находка.source}:{находка.line} — {находка.pattern}: "
                f"{находка.fragment}"
            )
        if not находки:
            self.stdout.write(self.style.SUCCESS("Совпадений нет"))
