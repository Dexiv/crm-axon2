"""Канал событий диалога: Server-Sent Events (ADR-0002, критерий 30.7).

Транспорт — обычный HTTP-запрос с типом `text/event-stream`. Переподключение
выполняет браузер сам, и он же присылает номер последнего полученного события в
заголовке `Last-Event-ID`. Поэтому догон пропущенного — не самодельный механизм,
а штатное поведение браузера; нам остаётся отдать события с номером больше
указанного.

Номер события — версия в журнале агрегата. Тот же номер служит ключом
постраничной выборки сообщений, поэтому переход с опроса на поток не меняет ни
порядок, ни границы: это один и тот же порядок, прочитанный двумя способами.

АУДИТОРИЯ. Состав полей задаётся отдельно для клиента и для сотрудника, и это не
удобство, а требование: клиент не получает внутренних идентификаторов
сотрудников, кодов причин и служебных подробностей. Он видит роль и факт, а не
устройство системы. Таблица ниже — единственное место, где это решается.

Событие, которого в таблице нет, **не публикуется никому**. Это отказ по
умолчанию: добавить событие и забыть про аудиторию — значит разослать его всем,
включая клиента, то есть именно то, что запрещено. Полноту таблицы проверяет
тест: он берёт все события, которые умеет применять агрегат диалога, и требует
для каждого записи здесь.

ЧЕГО ЗДЕСЬ НЕТ. Поток опрашивает журнал, а не подписывается на рассылку: каждое
соединение раз в секунду спрашивает у базы события после известного ему номера.
Это сознательный выбор для текущего объёма — он не требует ни очереди сообщений,
ни асинхронного сервера, и его цена видна и измеряема. При росте числа
подписчиков дешевле заменить именно это место: состав и порядок событий от
способа доставки не зависят, так что меняется доставка, а не контракт канала.
"""

from __future__ import annotations

import json
import logging
import time
from typing import Any, Callable, Iterator

from django.db import connection
from django.http import StreamingHttpResponse
from django.utils import timezone

from axon.core.events.models import EventLog, load

logger = logging.getLogger(__name__)

# Как часто спрашивать журнал о новых событиях.
POLL_SECONDS = 1.0

# Как часто отправлять пустую строку-подсказку, чтобы посредники не закрыли
# соединение по молчанию. Браузер такие строки игнорирует.
HEARTBEAT_SECONDS = 20.0

# Предельное время жизни одного соединения. По истечении поток закрывается, и
# браузер переподключается сам, прислав `Last-Event-ID`. Это не ограничение
# возможностей, а защита от вечных потоков: освобождает поток исполнения и
# соединение с базой, а подписчик не теряет ни одного события.
MAX_STREAM_SECONDS = 30 * 60

# Догон ограничен сутками (ADR-0002). Дальше дешевле перечитать состояние целиком,
# чем проигрывать историю: клиент получает признак «перезагрузи состояние».
CATCHUP_LIMIT = timezone.timedelta(hours=24)

# Сколько событий отдавать за один проход. Ограничение нужно, чтобы догон после
# долгого отсутствия не собирал в память всю историю диалога.
BATCH = 200

CLIENT = "client"
STAFF = "staff"


# ───────────────────────────── аудитория ─────────────────────────────


def _message(record: EventLog, *, for_staff: bool) -> dict[str, Any]:
    payload = record.payload
    данные = {
        # Номер события — то же, что `version` в ответе списка сообщений.
        # Он здесь обязателен: страница отличает новое сообщение от уже
        # показанного именно по нему, и без него второе сообщение подряд
        # выглядит повтором первого. Веб-чат из-за этого показывал только
        # первую реплику и молчал на все следующие (журнал Р-66).
        #
        # Да, номер дублирует поле `id` кадра. Это не лишнее: поле кадра
        # принадлежит протоколу канала, а `version` — форме сообщения, и форма
        # обязана совпадать с той, что отдаёт список сообщений. Иначе у
        # страницы два разных представления одного и того же.
        "version": record.version,
        "author": payload.get("author") or (record.actor or {}).get("kind") or "client",
        "text": payload.get("text"),
        "at": record.occurred_at.isoformat(),
    }
    if for_staff:
        # Сотруднику — идентификаторы: ему нужно понять, кто именно писал.
        данные["message_id"] = payload.get("message_id")
        данные["actor"] = record.actor
    return данные


def _handoff_for_client(record: EventLog) -> dict[str, Any]:
    # Ни имени, ни идентификатора, ни кода причины: клиенту сообщается факт.
    return {"text": "С вами продолжит сотрудник"}


def _handoff_for_staff(record: EventLog) -> dict[str, Any]:
    return {"reason_code": record.payload.get("reason_code"), "actor": record.actor}


def _only_staff(record: EventLog) -> dict[str, Any]:
    return {"payload": record.payload, "actor": record.actor}


def _fact_for_both(record: EventLog) -> dict[str, Any]:
    return {}


def _turn_for_staff(record: EventLog) -> dict[str, Any]:
    """Сотруднику — идентификатор хода: по нему он найдёт след и проверки."""
    return {"turn_id": record.payload.get("turn_id")}


# Событие → (что получает клиент, что получает сотрудник). `None` означает «не
# получает». Имя события наружу берётся из `НАРУЖУ`, чтобы внутренние названия
# событий журнала не становились частью контракта канала.
АУДИТОРИЯ: dict[str, tuple[Callable | None, Callable | None]] = {
    "message.received": (
        lambda r: _message(r, for_staff=False),
        lambda r: _message(r, for_staff=True),
    ),
    "message.sent": (
        lambda r: _message(r, for_staff=False),
        lambda r: _message(r, for_staff=True),
    ),
    # Открытие диалога несёт идентификаторы карточки клиента и версии профиля —
    # клиенту они не нужны и не положены. Сотруднику полезны.
    "dialog.opened": (None, _only_staff),
    # Перехват клиент не получает вовсе (ADR-0002): для него разговор просто
    # продолжается. Факт перехвата он узнает из `dialog.handoff`, если тот был.
    "dialog.taken": (None, _only_staff),
    "dialog.released": (None, _only_staff),
    # Клиент получает сам факт: «ответ готовится» и «ответ задерживается».
    # Идентификатор хода ему не нужен и не положен — это внутренняя величина
    # (К-4.1, таблица аудитории). Без события о задержке молчание системы
    # выглядит для человека так же, как её поломка.
    "assistant.working": (_fact_for_both, _turn_for_staff),
    "assistant.timeout": (_fact_for_both, _turn_for_staff),
    "dialog.handoff": (_handoff_for_client, _handoff_for_staff),
    "dialog.closed": (_fact_for_both, _fact_for_both),
}

# Имя события в потоке. Сообщения обоих направлений выходят одним именем
# `message.created`, как в таблице ADR-0002: для получателя это одно и то же
# событие, а кто автор — сказано в данных.
НАРУЖУ = {"message.received": "message.created", "message.sent": "message.created"}


def event_name(event_type: str) -> str:
    return НАРУЖУ.get(event_type, event_type)


def for_audience(record: EventLog, audience: str) -> dict[str, Any] | None:
    """Данные события для этой аудитории либо `None`, если ей не положено."""
    правило = АУДИТОРИЯ.get(record.event_type)
    if правило is None:
        # Отказ по умолчанию: событие без объявленной аудитории не рассылается.
        logger.error(
            "Событие %r не описано в таблице аудитории канала: не отправлено никому. "
            "Добавьте его в axon/api/channel.py",
            record.event_type,
        )
        return None
    для_клиента, для_сотрудника = правило
    построить = для_клиента if audience == CLIENT else для_сотрудника
    return None if построить is None else построить(record)


# ───────────────────────────── поток ─────────────────────────────


def _frame(name: str, data: dict[str, Any], *, event_id: int | None = None) -> bytes:
    строки = []
    if event_id is not None:
        строки.append(f"id: {event_id}")
    строки.append(f"event: {name}")
    строки.append(f"data: {json.dumps(data, ensure_ascii=False)}")
    return ("\n".join(строки) + "\n\n").encode("utf-8")


def _last_event_id(request) -> int:
    """Номер последнего полученного события из заголовка браузера.

    Негодное значение считается нулём, а не ошибкой: заголовок присылает браузер,
    и отказывать в подписке из-за испорченного значения — значит оставить
    подписчика без канала там, где достаточно начать сначала.
    """
    raw = request.headers.get("Last-Event-ID") or request.GET.get("after") or "0"
    try:
        return max(0, int(raw))
    except (TypeError, ValueError):
        return 0


def _too_old(aggregate_type: str, aggregate_id, after_version: int) -> bool:
    """Старше ли суток событие, с которого просят догон (ADR-0002)."""
    if after_version <= 0:
        return False
    событие = (
        EventLog.objects.filter(
            aggregate_type=aggregate_type,
            aggregate_id=aggregate_id,
            version=after_version,
        )
        .values_list("occurred_at", flat=True)
        .first()
    )
    if событие is None:
        # Номера нет в журнале: либо диалог перечитан заново, либо значение чужое.
        # Безопасно считать состояние неизвестным и попросить перезагрузку.
        return True
    return timezone.now() - событие > CATCHUP_LIMIT


def stream(request, *, aggregate_type: str, aggregate_id, audience: str) -> StreamingHttpResponse:
    """Поток событий агрегата для указанной аудитории.

    Права и принадлежность проверяет вызывающий — до создания потока. Здесь это
    делать уже поздно: тело потока исполняется после возврата ответа, и отказ
    внутри него превратился бы в обрыв соединения вместо внятного кода.
    """
    after = _last_event_id(request)

    def тело() -> Iterator[bytes]:
        начало = time.monotonic()
        последний = after
        последняя_подсказка = начало
        try:
            if _too_old(aggregate_type, aggregate_id, after):
                yield _frame("reload", {"reason": "catchup_window_exceeded"})
                последний = 0

            while time.monotonic() - начало < MAX_STREAM_SECONDS:
                события = load(
                    aggregate_type,
                    aggregate_id,
                    after_version=последний,
                    limit=BATCH,
                )
                for запись in события:
                    последний = запись.version
                    данные = for_audience(запись, audience)
                    if данные is None:
                        continue
                    yield _frame(
                        event_name(запись.event_type), данные, event_id=запись.version
                    )

                if события:
                    # Пачка могла упереться в предел: не спим, читаем дальше.
                    if len(события) == BATCH:
                        continue
                    последняя_подсказка = time.monotonic()

                if time.monotonic() - последняя_подсказка > HEARTBEAT_SECONDS:
                    # Строка-комментарий: держит соединение, браузер её игнорирует.
                    yield b": keep-alive\n\n"
                    последняя_подсказка = time.monotonic()

                time.sleep(POLL_SECONDS)
        finally:
            # Соединение с базой держал этот поток исполнения, и без явного
            # закрытия оно осталось бы занятым до истечения CONN_MAX_AGE.
            connection.close()

    ответ = StreamingHttpResponse(тело(), content_type="text/event-stream")
    ответ["Cache-Control"] = "no-cache"
    # Просьба посредникам не копить ответ в буфере: иначе события дойдут пачкой
    # в конце, и «без перезагрузки страницы» перестанет работать по факту.
    ответ["X-Accel-Buffering"] = "no"
    return ответ
