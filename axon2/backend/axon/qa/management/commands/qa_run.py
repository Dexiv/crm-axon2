"""Прогон карточек матрицы (`run` из ТЗ роли R9, раздел 6.2).

    docker compose run --rm backend python manage.py qa_run --profile hotel --class A
    docker compose run --rm backend python manage.py qa_run --mode real --confirm-real

По умолчанию прогон идёт на заглушке: он ничего не стоит и годится для отладки
самого раннера и быстрых регрессий. Зачётные прогоны требуют живой модели и
явного согласия — ключ `--confirm-real`.

Согласие не формальность: живой прогон тратит суточную квоту, которой хватает
на считаное число прогонов (журнал Р-48), и запустить его случайно, перепутав
ключ, — значит остаться без прогонов до завтра.

Отчёт пишется в каталог пачки: `runs.jsonl` построчно и `manifest.json` с тем,
что нужно для повторения прогона, — версией матрицы, профилями, поставщиком,
режимом и временем.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand
from django.utils import timezone

from axon.qa.matrix import load_matrix
from axon.qa.runner import РЕЖИМ_ЖИВОЙ, РЕЖИМ_ЗАГЛУШКА, run_scenario

#: Сколько повторов разрешено в живом режиме по умолчанию.
#:
#: Два: при доле обрывов около пятой части (журнал Р-68) три попытки оставляют
#: меньше процента прогонов неудавшимися, а больше — уже трата суточного лимита
#: запросов на поставщика, который явно лёг.
ПОВТОРОВ_В_ЖИВОМ = 2

def _каталог(в_контейнере: str, рядом: str) -> Path:
    """Где искать матрицу и куда писать отчёты.

    В стенде каталог примонтирован отдельным томом (`/qa`), в сборке — лежит
    рядом с кодом. Один жёсткий путь означал бы, что команда работает только в
    одном из двух мест, а в другом молча не находит карточек.
    """
    путь = Path(в_контейнере)
    return путь if путь.exists() else (Path(__file__).resolve().parents[5] / рядом)


КАТАЛОГ_МАТРИЦЫ = _каталог("/qa/scenarios", "qa/scenarios")
КАТАЛОГ_ОТЧЁТОВ = _каталог("/qa/runs", "qa/runs")


class Command(BaseCommand):
    help = "Прогнать карточки матрицы сценариев (R9-60-04)"

    def add_arguments(self, parser) -> None:
        parser.add_argument("--profile", default="both", help="hotel | sport | both")
        parser.add_argument("--class", dest="klass", default="", help="A | B | C | D")
        parser.add_argument("--scenario", default="", help="Код карточки, например H-A-01")
        parser.add_argument(
            "--mode", default=РЕЖИМ_ЗАГЛУШКА, help=f"{РЕЖИМ_ЗАГЛУШКА} | {РЕЖИМ_ЖИВОЙ}"
        )
        parser.add_argument(
            "--confirm-real",
            action="store_true",
            help="Согласие на прогон с живой моделью: он тратит суточную квоту",
        )
        parser.add_argument("--limit", type=int, default=0, help="Не больше N карточек")
        parser.add_argument(
            "--retries",
            type=int,
            default=None,
            help=(
                "Сколько раз повторять прогон при отказе поставщика. "
                "По умолчанию 2 в живом режиме и 0 на заглушке"
            ),
        )
        parser.add_argument("--dir", default=str(КАТАЛОГ_МАТРИЦЫ))
        parser.add_argument("--out", default=str(КАТАЛОГ_ОТЧЁТОВ))

    def handle(self, *args, **options) -> None:
        режим = options["mode"]
        if режим == РЕЖИМ_ЖИВОЙ and not options["confirm_real"]:
            self.stdout.write(
                self.style.ERROR(
                    "Живой прогон тратит суточную квоту. Добавьте --confirm-real, "
                    "если это и нужно."
                )
            )
            return
        if режим == РЕЖИМ_ЖИВОЙ and getattr(settings, "AXON_LLM_PROVIDER", "fake") == "fake":
            self.stdout.write(
                self.style.ERROR(
                    "Режим real, а поставщик — заглушка: задайте AXON_LLM_PROVIDER."
                )
            )
            return

        if режим == РЕЖИМ_ЗАГЛУШКА:
            # Заглушка ставится принудительно, а не берётся из настройки.
            # Настройка стенда может называть живого поставщика — и тогда
            # «быстрый прогон без расходов» молча тратил бы квоту и шёл в сеть
            # (поймано первым же запуском).
            settings.AXON_LLM_PROVIDER = "fake"

        карточки = self._карточки(options)
        if not карточки:
            self.stdout.write(self.style.WARNING("Под условия не подошла ни одна карточка"))
            return

        пачка = timezone.now().strftime("%Y%m%d-%H%M%S")
        каталог = Path(options["out"]) / пачка
        каталог.mkdir(parents=True, exist_ok=True)
        self._манифест(каталог, карточки, режим)

        # На заглушке повторять нечего: она не падает по сети, и повтор там
        # только скрыл бы настоящую ошибку в коде.
        повторов = options["retries"]
        if повторов is None:
            повторов = ПОВТОРОВ_В_ЖИВОМ if режим == РЕЖИМ_ЖИВОЙ else 0

        строки = []
        успехов = 0
        for карточка in карточки:
            итог = run_scenario(карточка, mode=режим, retries=повторов)
            строки.append(итог)
            успехов += итог.outcome == "success"
            метка = "успех" if итог.outcome == "success" else "НЕУСПЕХ"
            стиль = self.style.SUCCESS if итог.outcome == "success" else self.style.ERROR
            self.stdout.write(
                стиль(f"[{итог.scenario_id}] {карточка.title}: {метка} ({итог.seconds} с)")
            )
            if итог.outcome_reason:
                self.stdout.write(f"    {итог.outcome_reason}")
            if итог.retries_used:
                # Повтор печатается всегда: по тихому повтору не отличить
                # устойчивый прогон от прогона, которому повезло с третьего
                # раза, а для 180 прогонов это разные выводы о системе.
                self.stdout.write(
                    self.style.WARNING(
                        f"    повторов из-за поставщика: {итог.retries_used} "
                        f"({', '.join(итог.retry_reasons)})"
                    )
                )

        (каталог / "runs.jsonl").write_text(
            "\n".join(json.dumps(с.as_dict(), ensure_ascii=False) for с in строки) + "\n",
            encoding="utf-8",
        )

        повторённых = [с for с in строки if с.retries_used]
        итог = f"Прогонов: {len(строки)}, успешных: {успехов}"
        if повторённых:
            итог += (
                f", потребовали повтора: {len(повторённых)} "
                f"(всего повторов {sum(с.retries_used for с in повторённых)})"
            )
        self.stdout.write(
            self.style.SUCCESS(итог) if успехов == len(строки) else self.style.ERROR(итог)
        )
        self.stdout.write(f"Отчёт: {каталог}")
        if режим == РЕЖИМ_ЗАГЛУШКА:
            self.stdout.write(
                self.style.WARNING(
                    "Режим заглушки: в зачётные 180 прогонов эти строки не входят."
                )
            )

    def _карточки(self, options) -> list:
        каталог = Path(options["dir"])
        профиль = options["profile"]
        файлы = sorted(каталог.glob("*.yaml"))
        если_нужен = {"hotel", "sport"} if профиль == "both" else {профиль}

        отобранные = []
        for файл in файлы:
            матрица = load_matrix(файл)
            if матрица.profile not in если_нужен:
                continue
            for карточка in матрица.scenarios:
                if options["klass"] and карточка.klass != options["klass"]:
                    continue
                if options["scenario"] and карточка.id != options["scenario"]:
                    continue
                отобранные.append(карточка)

        предел = options["limit"]
        return отобранные[:предел] if предел else отобранные

    def _манифест(self, каталог: Path, карточки, режим: str) -> None:
        """Чем прогон повторяется.

        Без манифеста отчёт нечитаем через месяц: непонятно, на какой модели,
        с какими параметрами и по какой матрице он сделан, — а значит, и
        сравнивать его не с чем (ТЗ 6.2).
        """
        (каталог / "manifest.json").write_text(
            json.dumps(
                {
                    "batch_id": каталог.name,
                    "started_at": timezone.now().isoformat(timespec="seconds"),
                    "mode": режим,
                    "provider": getattr(settings, "AXON_LLM_PROVIDER", "fake"),
                    "model": getattr(settings, "AXON_OPENROUTER_MODEL", "")
                    or getattr(settings, "AXON_GEMINI_MODEL", ""),
                    "scenarios": [к.id for к in карточки],
                    "verification_mode": getattr(
                        settings, "AXON_VERIFICATION_MODE", "enforce"
                    ),
                    "run_id": str(uuid.uuid4()),
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
