"""Построение проекций из событий (ADR-0005).

Проекции обновляются **синхронно, в той же транзакции**, что и запись события.
Это сознательный выбор, а не упрощение:

* при нагрузке из ТЗ 6.3.1 асинхронное построение не даёт выигрыша — процессор
  занят единицами процентов, и очередь проекций добавила бы только задержку;
* зато она добавила бы класс ошибок «заявка создана, а в списке её ещё нет»,
  который разбирают часами;
* отказ подписчика откатывает и запись события: проекция, молча отставшая от
  журнала, хуже, чем отказ операции.

Если нагрузка вырастет настолько, что запись станет узким местом, построение
выносится в очередь — подписчик уже отделён от ядра, менять придётся только его.

Тот же код используется для пересборки с нуля (команда `rebuild_projections`),
поэтому путь построения ровно один: расхождение между «живым» и «пересобранным»
невозможно по построению.
"""

from __future__ import annotations

from typing import Iterable

from django.db.models import Max

from axon.core.events.models import EventLog
from axon.core.tenancy import in_system_scope
from axon.projections.models import DialogListItem, ProjectionState, RequestListItem

PREVIEW_LIMIT = 200


def handle(records: Iterable[EventLog]) -> None:
    """Применить записанные события к проекциям."""
    for record in records:
        handler = _HANDLERS.get(record.event_type)
        if handler is None:
            continue
        handler(record)


# ─────────────────────────── заявки ───────────────────────────


def _next_request_number(organization_id) -> int:
    manager = RequestListItem.all_objects if in_system_scope() else RequestListItem.objects
    current = manager.filter(organization_id=organization_id).aggregate(
        value=Max("number")
    )["value"]
    return (current or 0) + 1


def _request_created(record: EventLog) -> None:
    payload = record.payload
    RequestListItem.all_objects.update_or_create(
        id=record.aggregate_id,
        defaults={
            "organization_id": record.organization_id,
            "dialog_id": payload.get("dialog_id"),
            "profile_version_id": payload.get("profile_version_id"),
            "status": "new",
            "fields": payload.get("fields") or {},
            "number": _next_request_number(record.organization_id),
            "created_at": record.occurred_at,
            "updated_at": record.occurred_at,
            "source_version": record.version,
        },
    )


def _request_fields_updated(record: EventLog) -> None:
    item = _get_request(record)
    if item is None:
        return
    for code, change in record.payload["changes"].items():
        item.fields[code] = change["to"]
    _save_request(item, record)


def _request_status_changed(record: EventLog) -> None:
    item = _get_request(record)
    if item is None:
        return
    item.status = record.payload["to"]
    _save_request(item, record)


def _request_assigned(record: EventLog) -> None:
    item = _get_request(record)
    if item is None:
        return
    item.assignee_id = record.payload["user_id"]
    _save_request(item, record)


def _get_request(record: EventLog) -> RequestListItem | None:
    return RequestListItem.all_objects.filter(id=record.aggregate_id).first()


def _save_request(item: RequestListItem, record: EventLog) -> None:
    item.updated_at = record.occurred_at
    item.source_version = record.version
    # Запись идёт в обход тенантного менеджера намеренно: построение проекции
    # работает от имени системы и уже знает организацию из самого события.
    # инвариант АИ-10: разрешено, проекция строится по организации из события
    RequestListItem.all_objects.filter(pk=item.pk).update(
        fields=item.fields,
        status=item.status,
        assignee_id=item.assignee_id,
        updated_at=item.updated_at,
        source_version=item.source_version,
    )


# ─────────────────────────── диалоги ───────────────────────────


def _dialog_opened(record: EventLog) -> None:
    payload = record.payload
    DialogListItem.all_objects.update_or_create(
        id=record.aggregate_id,
        defaults={
            "organization_id": record.organization_id,
            "client_id": payload.get("client_id"),
            "profile_version_id": payload.get("profile_version_id"),
            "channel": payload.get("channel") or "",
            "created_at": record.occurred_at,
            "updated_at": record.occurred_at,
            "source_version": record.version,
        },
    )


def _dialog_message(record: EventLog) -> None:
    text = (record.payload.get("text") or "")[:PREVIEW_LIMIT]
    _update_dialog(
        record,
        message_count=_dialog_field(record, "message_count", default=0) + 1,
        last_message_at=record.occurred_at,
        last_message_preview=text,
    )


def _dialog_taken(record: EventLog) -> None:
    _update_dialog(
        record, assigned_to_human=record.payload["user_id"], handoff_reason=""
    )


def _dialog_released(record: EventLog) -> None:
    _update_dialog(record, assigned_to_human=None)


def _dialog_handoff(record: EventLog) -> None:
    _update_dialog(record, handoff_reason=record.payload["reason_code"])


def _dialog_closed(record: EventLog) -> None:
    _update_dialog(record, closed=True)


def _dialog_field(record: EventLog, name: str, default):
    value = (
        DialogListItem.all_objects.filter(id=record.aggregate_id)
        .values_list(name, flat=True)
        .first()
    )
    return default if value is None else value


def _update_dialog(record: EventLog, **changes) -> None:
    changes["updated_at"] = record.occurred_at
    changes["source_version"] = record.version
    # инвариант АИ-10: разрешено, проекция строится по организации из события
    DialogListItem.all_objects.filter(id=record.aggregate_id).update(**changes)


_HANDLERS = {
    "request.created": _request_created,
    "request.fields_updated": _request_fields_updated,
    "request.status_changed": _request_status_changed,
    "request.assigned": _request_assigned,
    "dialog.opened": _dialog_opened,
    "message.received": _dialog_message,
    "message.sent": _dialog_message,
    "dialog.taken": _dialog_taken,
    "dialog.released": _dialog_released,
    "dialog.handoff": _dialog_handoff,
    "dialog.closed": _dialog_closed,
}


def rebuild() -> dict[str, int]:
    """Пересобрать проекции с нуля (ADR-0005).

    Вызывается только из `system_scope`: обход идёт поверх всех организаций.
    Возвращает счётчики для отчёта.
    """
    if not in_system_scope():
        raise RuntimeError("rebuild() вызывается только внутри system_scope()")

    # инвариант АИ-10: разрешено, пересборка идёт поверх всех организаций
    RequestListItem.all_objects.all().delete()
    # инвариант АИ-10: разрешено, пересборка идёт поверх всех организаций
    DialogListItem.all_objects.all().delete()

    processed = 0
    last_id = 0
    # инвариант АИ-10: разрешено, пересборка идёт поверх всех организаций
    for record in EventLog.all_objects.order_by("id").iterator(chunk_size=2000):
        handler = _HANDLERS.get(record.event_type)
        if handler is not None:
            handler(record)
        processed += 1
        last_id = record.id

    ProjectionState.objects.update_or_create(
        name="lists", defaults={"last_event_id": last_id}
    )
    return {
        "событий": processed,
        "заявок": RequestListItem.all_objects.count(),
        "диалогов": DialogListItem.all_objects.count(),
    }
