"""Проверка матрицы сценариев (`validate-matrix` из ТЗ роли R9, раздел 6.2).

    docker compose run --rm backend python manage.py qa_validate

Проверяется не код, а **данные испытаний**: состав классов, уникальность
идентификаторов, полнота карточек, заранее заданные случаи передачи сотруднику.

Почему это отдельная команда, а не часть прогона. Ошибка в матрице не выглядит
ошибкой: пропущенная карточка или задвоенный идентификатор превращаются не в
падение, а в тихо неполный прогон — отчёт выглядит убедительно, просто проверено
меньше, чем кажется. Поэтому матрица проверяется до того, как потрачен первый
токен.
"""

from __future__ import annotations

from pathlib import Path

from django.core.management.base import BaseCommand

from axon.adapters.registry import registry as adapters
from axon.qa.matrix import load_matrix, validate

#: Где лежат карточки. Вне пакета кода нарочно: это данные испытаний, и пишет
#: их роль, которая не писала правила проверки (ТЗ 6.1).
#:
#: В стенде каталог примонтирован отдельным томом, в сборке лежит рядом с
#: кодом. Один жёсткий путь означал бы, что команда работает только в одном из
#: двух мест, а в другом молча не находит карточек.
_В_КОНТЕЙНЕРЕ = Path("/qa/scenarios")
КАТАЛОГ = (
    _В_КОНТЕЙНЕРЕ
    if _В_КОНТЕЙНЕРЕ.exists()
    else Path(__file__).resolve().parents[5] / "qa" / "scenarios"
)


class Command(BaseCommand):
    help = "Проверить матрицу сценариев (R9-60-01)"

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--dir",
            type=str,
            default=str(КАТАЛОГ),
            help="Каталог с файлами матрицы",
        )

    def handle(self, *args, **options) -> None:
        каталог = Path(options["dir"]).resolve()
        файлы = sorted(каталог.glob("*.yaml"))
        if not файлы:
            self.stdout.write(self.style.ERROR(f"В {каталог} нет файлов матрицы"))
            return

        всего_замечаний = 0
        for файл in файлы:
            матрица = load_matrix(файл)
            операции = _операции_профиля(матрица.profile)
            замечания = validate(матрица, known_operations=операции)
            всего_замечаний += len(замечания)

            состав = ", ".join(
                f"{к}: {len(матрица.by_class(к))}" for к in ("A", "B", "C", "D")
            )
            строка = f"{файл.name}: {len(матрица.scenarios)} карточек ({состав})"
            self.stdout.write(
                self.style.SUCCESS(строка) if not замечания else self.style.ERROR(строка)
            )
            for замечание in замечания:
                self.stdout.write(f"    [{замечание.scenario_id}] {замечание.message}")

        итог = f"Замечаний: {всего_замечаний}"
        self.stdout.write(
            self.style.SUCCESS(итог) if not всего_замечаний else self.style.ERROR(итог)
        )


def _операции_профиля(имя: str) -> frozenset[str]:
    """Что умеет адаптер профиля.

    Берётся у реестра, а не перечисляется в команде: список операций — это
    свойство адаптера, и вторая его копия разошлась бы с первой молча.
    """
    версии = [в for и, в in adapters.available() if и == имя]
    if not версии:
        return frozenset()
    return adapters.capabilities(имя, sorted(версии)[-1])
