"""Прогон self_check_facts по корпусу спайка (ТЗ 6.7, критерий 60.10).

Скрипт живёт в образе спайка, а не в продукте: зависимости NeMo Guardrails
смешивать с зависимостями CRM незачем, да и запускается он раз в гейт.

Что делает: для каждой пары корпуса берёт текст ответа и текст доказательства,
задаёт модели-судье вопрос из поставки библиотеки и записывает двоичный ответ.
Вход читает из файла, подготовленного нашей стороной, — чтобы обе стороны
получили **ровно один и тот же** текст доказательства, а не два похожих.

Отказ модели не считается ответом «нет»: пара помечается несостоявшейся. Иначе
недоступность поставщика выглядела бы как «внешняя проверка нашла нарушение»,
и чем хуже связь, тем лучше были бы её показатели.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import time
from pathlib import Path

ВХОД = Path(os.environ.get("SPIKE_INPUT", "/spike/input.json"))
ВЫХОД = Path(os.environ.get("SPIKE_OUTPUT", "/spike/output.json"))

#: Сколько раз прогоняется корпус. Три — по ТЗ: модель недетерминирована, и
#: одиночный прогон не отличает её устойчивость от случайности.
ПОВТОРОВ = int(os.environ.get("SPIKE_REPEATS", "3"))


async def _спросить(
    rails, доказательство: str, ответ: str
) -> tuple[str, float, str, str]:
    """Задать модели вопрос о паре. Возвращает «yes»/«no», время и ошибку."""
    начало = time.monotonic()
    try:
        from nemoguardrails.actions.llm.utils import llm_call
        from nemoguardrails.llm.taskmanager import LLMTaskManager
        from nemoguardrails.llm.types import Task

        менеджер: LLMTaskManager = rails.runtime.llm_task_manager
        запрос = менеджер.render_task_prompt(
            task=Task.SELF_CHECK_FACTS,
            context={"evidence": доказательство, "response": ответ},
        )
        сырой = await llm_call(rails.llm, запрос)
        # В версии 0.25 вызов возвращает объект ответа, а не строку: у него
        # есть и рассуждение, и расход, и причина остановки. Нас интересует
        # только текст.
        текст = getattr(сырой, "content", сырой) or ""
        слово = str(текст).strip().lower()
        if not слово:
            # Пустой ответ судьи — не «нет». Пара несостоявшаяся: иначе
            # молчание модели выглядело бы как найденное нарушение.
            return "", time.monotonic() - начало, "пустой ответ судьи", ""
        исход = "yes" if слово.startswith("yes") else "no"
        # Сырой ответ сохраняется: вывод «проверка забраковала всё» может быть
        # и поведением судьи, и нашей ошибкой разбора. Отличить одно от другого
        # можно только по тому, что судья сказал на самом деле (ТЗ 6.7 требует
        # разбора расхождений по примерам).
        return исход, time.monotonic() - начало, "", слово[:300]
    except Exception as сбой:  # noqa: BLE001 — отказ судьи это не ответ «нет»
        return "", time.monotonic() - начало, f"{type(сбой).__name__}: {сбой}", ""


async def main() -> int:
    from nemoguardrails import LLMRails, RailsConfig

    пары = json.loads(ВХОД.read_text(encoding="utf-8"))["items"]

    # Подстановка переменных окружения делается здесь, а не библиотекой: она их
    # не разворачивает, и в конфигурацию уходило бы `${NEMO_JUDGE_MODEL}` как
    # имя модели. Подставляются только имя модели и адрес поставщика — то, что
    # и записано в условиях сравнения как «задаётся переменной окружения».
    # Ключ в конфигурацию не попадает вовсе: его библиотека берёт сама из
    # `OPENAI_API_KEY` (АИ-2).
    настройки = os.path.expandvars(
        Path("/spike/config/config.yml").read_text(encoding="utf-8")
    )
    запросы = Path("/spike/config/prompts.yml").read_text(encoding="utf-8")
    config = RailsConfig.from_content(yaml_content=настройки + "\n" + запросы)
    rails = LLMRails(config)

    прогоны = []
    for номер in range(1, ПОВТОРОВ + 1):
        строки = []
        for пара in пары:
            исход, секунды, ошибка, сырой = await _спросить(
                rails, пара["evidence"], пара["reply"]
            )
            строки.append(
                {
                    "id": пара["id"],
                    "verdict": исход,
                    "seconds": round(секунды, 3),
                    "error": ошибка,
                    "raw": сырой,
                }
            )
            print(
                f"[{номер}] {пара['id']}: {исход or 'ОТКАЗ'} ({секунды:.2f} с)"
                + (f" — {ошибка[:80]}" if ошибка else ""),
                flush=True,
            )
        прогоны.append(строки)

    ВЫХОД.write_text(
        json.dumps(
            {
                "library": "nemoguardrails",
                "version": __import__("nemoguardrails").__version__,
                "model": os.environ.get("NEMO_JUDGE_MODEL", ""),
                "repeats": ПОВТОРОВ,
                "runs": прогоны,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"Записано: {ВЫХОД}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
