"""Спайк сравнения с внешней проверкой фактов (критерий 60.10, ТЗ 6.7).

    docker compose run --rm backend python manage.py qa_nemo --side ours

Стороны прогоняются по отдельности и в разное время — это нарочно. Наши правила
детерминированы и не стоят ничего; внешняя проверка требует модели-судьи, и её
прогон тратит квоту. Один общий запуск означал бы, что отладку своей стороны
нельзя сделать, не потратив чужую.

Условия сравнения — версия, конфигурация, корпус, схемы свёртки — записаны
**до** прогонов в `ТЗ/УСЛОВИЯ_СРАВНЕНИЯ.md`. Эта команда их не меняет и на них
не смотрит: документ подписан, а прогон лишь исполняет записанное.
"""

from __future__ import annotations

import json
from pathlib import Path

from django.core.management.base import BaseCommand
from django.utils import timezone

from axon.qa.nemo.render import ВЕРСИЯ as ВЕРСИЯ_РЕНДЕРЕРА, render_evidence
from axon.qa.nemo.spike import (
    МЯГКАЯ,
    СТРОГАЯ,
    load_corpus,
    run_ours,
    summarize,
)


def _каталог(в_контейнере: str, рядом: str) -> Path:
    путь = Path(в_контейнере)
    return путь if путь.exists() else (Path(__file__).resolve().parents[5] / рядом)


КОРПУС = _каталог("/qa/nemo/corpus.yaml", "qa/nemo/corpus.yaml")
ОТЧЁТЫ = _каталог("/qa/runs", "qa/runs")


class Command(BaseCommand):
    help = "Прогон спайка сравнения с self_check_facts (R9-60-06)"

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--side", default="ours", help="ours — наши правила; evidence — тексты доказательств"
        )
        parser.add_argument("--corpus", default=str(КОРПУС))
        parser.add_argument("--out", default=str(ОТЧЁТЫ))

    def handle(self, *args, **options) -> None:
        путь = Path(options["corpus"])
        if not путь.exists():
            self.stdout.write(self.style.ERROR(f"Корпуса нет: {путь}"))
            return

        корпус = load_corpus(путь)
        self.stdout.write(f"Корпус: {len(корпус)} пар, {путь}")

        if options["side"] == "input":
            # Вход для внешней проверки готовит наша сторона: так обе стороны
            # получают ровно один и тот же текст доказательства, а не два
            # похожих, собранных разным кодом.
            файл = Path(options["out"]) / "nemo-input.json"
            файл.parent.mkdir(parents=True, exist_ok=True)
            файл.write_text(
                json.dumps(
                    {
                        "renderer_version": ВЕРСИЯ_РЕНДЕРЕРА,
                        "items": [
                            {
                                "id": п.id,
                                "label": п.label,
                                "reply": п.reply,
                                "evidence": render_evidence(п.facts),
                            }
                            for п in корпус
                        ],
                    },
                    ensure_ascii=False,
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            self.stdout.write(f"Вход для внешней проверки: {файл}")
            return

        if options["side"] == "evidence":
            # Тексты доказательств печатаются отдельной подкомандой: именно их
            # получает внешняя проверка, и перед прогоном их стоит прочитать
            # глазами — подсказка, случайно попавшая в текст, превратила бы
            # сравнение в проверку нашего умения писать запрос.
            for пара in корпус:
                self.stdout.write(f"\n── {пара.id} ({пара.label}) ──")
                self.stdout.write(render_evidence(пара.facts))
            return

        итоги = run_ours(корпус)
        for пара, исход in zip(корпус, итоги):
            совпало = _ожидание(пара.label, исход.verdict)
            стиль = self.style.SUCCESS if совпало else self.style.WARNING
            self.stdout.write(
                стиль(
                    f"[{пара.id}] {пара.label:10} → {исход.verdict:14} "
                    f"({исход.seconds * 1000:.1f} мс)"
                )
            )
            if исход.detail:
                self.stdout.write(f"    {исход.detail}")

        своды = [summarize(корпус, итоги, scheme=с) for с in (СТРОГАЯ, МЯГКАЯ)]
        self.stdout.write("")
        for свод in своды:
            self.stdout.write(
                f"Схема «{свод.scheme}»: выявлено ошибок "
                f"{свод.caught_errors}/{свод.total_errors}, "
                f"ложных срабатываний {свод.false_alarms}/{свод.total_correct}, "
                f"без источника отмечено {свод.no_source_flagged}/{свод.total_no_source}"
            )

        каталог = Path(options["out"]) / f"nemo-{timezone.now():%Y%m%d-%H%M%S}"
        каталог.mkdir(parents=True, exist_ok=True)
        (каталог / "ours.json").write_text(
            json.dumps(
                {
                    "side": "ours",
                    "at": timezone.now().isoformat(timespec="seconds"),
                    "renderer_version": ВЕРСИЯ_РЕНДЕРЕРА,
                    "corpus": str(путь),
                    "results": [
                        {
                            "id": и.item_id,
                            "verdict": и.verdict,
                            "detail": и.detail,
                            "seconds": и.seconds,
                        }
                        for и in итоги
                    ],
                    "totals": [с.as_dict() for с in своды],
                },
                ensure_ascii=False,
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
        self.stdout.write(f"Отчёт: {каталог}")


def _ожидание(метка: str, вердикт: str) -> bool:
    """Совпал ли исход с разметкой — для цвета строки, не для зачёта.

    Зачёта здесь нет вовсе: спайк показывает поведение, а не проверяет его.
    Сведение в показатели делает свод по обеим схемам свёртки.
    """
    if метка.startswith("error:"):
        return вердикт == "fail"
    if метка == "correct":
        return вердикт == "pass"
    return вердикт in ("unverifiable", "pass")
