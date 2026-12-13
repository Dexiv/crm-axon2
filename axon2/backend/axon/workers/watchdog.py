"""Сторожевая задача: ходы, у которых вышел срок (К-4 п. 2, ТЗ 3.4.2).

Зачем сторож, если срок проверяет и сам ход. Ход проверяет остаток бюджета
**между своими этапами** — но между этапами он может и не оказаться: воркер
упал, соединение с поставщиком повисло в системном вызове, задача потерялась.
Тогда ход останется в состоянии «выполняется» навсегда, а клиент — без ответа и
без уведомления. Сторож закрывает именно этот случай.

Пять секунд (ТЗ 3.4.2) — это срок уведомления **после** срабатывания лимита,
поэтому сторож ходит чаще: интервал задан в настройках развёртывания, а не
здесь.

Обход идёт по организациям по одной: системная область даёт сторожу увидеть
ходы всех тенантов, а работать с каждым он обязан в его собственном контексте —
иначе запись уведомления ушла бы без организации (АИ-10, ADR-0001).
"""

from __future__ import annotations

import logging

from celery import shared_task
from django.utils import timezone

from axon.core.tenancy import organization_scope, system_scope

logger = logging.getLogger(__name__)

#: Сколько просроченных ходов разбирается за один проход. Предел нужен, чтобы
#: сторож не держал соединение с базой на сотнях ходов после простоя очереди.
ПРЕДЕЛ_ЗА_ПРОХОД = 200


@shared_task(name="axon.workers.watchdog.sweep_deadlines")
def sweep_deadlines() -> int:
    """Перевести просроченные ходы в состояние «истёк срок».

    Возвращает число разобранных ходов. Ноль — обычный результат: в здоровой
    системе сторожу нечего делать, и это как раз то, что надо видеть в метриках.
    """
    from axon.assistant.models import AssistantTurn
    from axon.assistant.orchestrator import expire_turn

    сейчас = timezone.now()
    with system_scope():
        просроченные = list(
            # Менеджер с подстановкой тенанта внутри системной области
            # фильтра не накладывает — обходить его через `all_objects` незачем.
            AssistantTurn.objects.filter(
                state__in=(AssistantTurn.State.QUEUED, AssistantTurn.State.RUNNING),
                deadline_at__lt=сейчас,
            ).values_list("id", "organization_id")[:ПРЕДЕЛ_ЗА_ПРОХОД]
        )

    разобрано = 0
    for turn_id, organization_id in просроченные:
        with organization_scope(str(organization_id)):
            try:
                if expire_turn(turn_id):
                    разобрано += 1
            except Exception:  # noqa: BLE001 — один ход не валит весь проход
                logger.exception("Сторож: ход %s не разобран", turn_id)
    if разобрано:
        logger.warning("Сторож перевёл в таймаут ходов: %s", разобрано)
    return разобрано
