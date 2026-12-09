"""Проекции: строки списков, общие идентификаторы агрегатов, пересборка.

По устройству журнала идентификатор агрегата уникален только в пределах организации,
поэтому у двух организаций могут быть строки проекции с одним и тем же `aggregate_id`.
Проекция, где хоть один запрос ищет по `aggregate_id` без организации, перепишет или
отдаст чужую строку.
"""

from __future__ import annotations

import pytest
from django.db import transaction

from axon.core.dialog.aggregate import Dialog
from axon.core.events.models import EventLog
from axon.core.request.aggregate import Request, Status
from axon.core.tenancy import TenantContextMissing, organization_scope, system_scope
from axon.projections.models import DialogListItem, RequestListItem
from axon.projections.projector import handle, rebuild
from tests.conftest import SHARED_DIALOG_ID, SHARED_REQUEST_ID, rows_in_db

pytestmark = pytest.mark.django_db

ПОЛЯ_ЗАЯВКИ = (
    "organization_id", "aggregate_id", "dialog_id", "profile_version_id", "status",
    "assignee_id", "fields", "number", "created_at", "updated_at", "source_version",
)
ПОЛЯ_ДИАЛОГА = (
    "organization_id", "aggregate_id", "client_id", "profile_version_id", "channel",
    "assigned_to_human", "handoff_reason", "closed", "message_count", "last_message_at",
    "last_message_preview", "created_at", "updated_at", "source_version",
)


def снимок_проекций(**filters) -> dict:
    """Все строки проекций (мимо фильтра), ключ (таблица, организация, агрегат)."""
    result = {}
    for model, поля, имя in ((RequestListItem, ПОЛЯ_ЗАЯВКИ, "r"), (DialogListItem, ПОЛЯ_ДИАЛОГА, "d")):
        for row in rows_in_db(model, **filters):
            result[(имя, row.organization_id, row.aggregate_id)] = tuple(
                getattr(row, f) if f != "fields" else repr(sorted(row.fields.items()))
                for f in поля
            )
    return result


def test_iso_p01_общий_идентификатор_у_каждой_организации_своя_строка(world):
    for me, other in ((world.a, world.b), (world.b, world.a)):
        with organization_scope(me.org.id):
            заявки = list(RequestListItem.objects.filter(aggregate_id=SHARED_REQUEST_ID))
            диалоги = list(DialogListItem.objects.filter(aggregate_id=SHARED_DIALOG_ID))
        assert len(заявки) == 1 and len(диалоги) == 1
        assert me.canary in заявки[0].fields["note"]
        assert other.canary not in заявки[0].fields["note"]
        assert me.canary in диалоги[0].last_message_preview
        assert other.canary not in диалоги[0].last_message_preview
        assert заявки[0].organization_id == диалоги[0].organization_id == me.org.id


def test_iso_p02_события_общего_агрегата_одной_организации_не_трогают_строки_другой(world):
    """Все виды событий над общим идентификатором в A, B не меняется ни в одном поле."""
    до_b = снимок_проекций(organization_id=world.b.org.id)
    до_a = снимок_проекций(organization_id=world.a.org.id)

    with organization_scope(world.a.org.id):
        заявка = Request.load(SHARED_REQUEST_ID)
        заявка.update_fields(values={"note": "изменено в A"})
        заявка.change_status(to=Status.IN_PROGRESS)
        заявка.assign(user_id=str(world.a.staff.id))
        заявка.commit()

        диалог = Dialog.load(SHARED_DIALOG_ID)
        диалог.receive_message(text="сообщение в A")
        диалог.take_over(user_id=str(world.a.staff.id))
        диалог.send_staff_message(text="ответ сотрудника A", user_id=str(world.a.staff.id))
        диалог.release(user_id=str(world.a.staff.id))
        диалог.handoff(reason_code="client_request")
        диалог.close()
        диалог.commit()

    assert снимок_проекций(organization_id=world.b.org.id) == до_b
    после_a = снимок_проекций(organization_id=world.a.org.id)
    assert после_a != до_a, "контроль: строки A действительно изменились"
    строка = после_a[("r", world.a.org.id, SHARED_REQUEST_ID)]
    assert "in_progress" in строка and "изменено в A" in str(строка)


def test_iso_p03_проектор_не_применяет_события_чужой_организации(world):
    """Воркер по ошибке отдаёт проектору записи B из контекста A. Допустим отказ или
    пустой эффект; недопустимо изменение строк любой из организаций."""
    события_b = rows_in_db(EventLog, organization_id=world.b.org.id)
    assert события_b
    до = снимок_проекций()
    with organization_scope(world.a.org.id):
        try:
            with transaction.atomic():
                handle(события_b)
        except Exception:  # noqa: BLE001 — отказ допустим
            pass
    assert снимок_проекций() == до


def test_iso_p04_пересборка_только_из_системного_контекста(world):
    with pytest.raises(RuntimeError):
        rebuild()
    with organization_scope(world.a.org.id):
        with pytest.raises(RuntimeError):
            rebuild()
        assert RequestListItem.objects.count() == world.a.request_total


def test_iso_p05_пересборка_с_общими_идентификаторами_не_смешивает_организации(world):
    """Пересобранные проекции совпадают с «живыми» построчно, а общие агрегаты
    остаются двумя разными строками. Сначала делаем историю разнообразной."""
    for tenant in (world.a, world.b):
        with organization_scope(tenant.org.id):
            заявка = Request.load(SHARED_REQUEST_ID)
            заявка.change_status(to=Status.IN_PROGRESS)
            заявка.assign(user_id=str(tenant.staff.id))
            заявка.commit()
            диалог = Dialog.load(SHARED_DIALOG_ID)
            диалог.take_over(user_id=str(tenant.staff.id))
            диалог.send_staff_message(text=f"{tenant.canary} ответ", user_id=str(tenant.staff.id))
            диалог.commit()

    живое = снимок_проекций()
    with system_scope():
        rebuild()
    пересобранное = снимок_проекций()

    assert set(пересобранное) == set(живое), "набор строк после пересборки отличается"
    расхождения = [k for k in живое if живое[k] != пересобранное[k]]
    assert not расхождения, f"строки отличаются после пересборки: {расхождения[:3]}"
    for организация in (world.a.org.id, world.b.org.id):
        assert ("r", организация, SHARED_REQUEST_ID) in пересобранное
        assert ("d", организация, SHARED_DIALOG_ID) in пересобранное


def test_iso_p06_нумерация_заявок_независима_между_организациями(world):
    """Сквозной номер «в пределах организации»: добавление заявок в B не двигает номера
    A, иначе по номерам можно считать чужую активность."""
    def номера(tenant):
        with organization_scope(tenant.org.id):
            return sorted(RequestListItem.objects.values_list("number", flat=True))

    ожидается = list(range(1, world.a.request_total + 1))
    assert номера(world.a) == ожидается
    assert номера(world.b) == ожидается

    with organization_scope(world.b.org.id):
        for _ in range(3):
            лишняя = Request.new()
            лишняя.create(dialog_id=world.b.dialog_id, profile_version_id=world.b.profile_version_id, fields={})
            лишняя.commit()
    assert номера(world.a) == ожидается


def test_iso_p07_проекция_вне_контекста_не_читается(world):
    with pytest.raises(TenantContextMissing):
        list(RequestListItem.objects.all())
    with pytest.raises(TenantContextMissing):
        list(DialogListItem.objects.all())


def test_iso_p08_таблица_позиции_проекций_не_раскрывает_данные_организаций(world):
    """`ProjectionState` не тенантная: хранит общую позицию журнала. Она не должна
    содержать ничего, кроме имени и числа (никакой организации, текста, идентификатора)."""
    from axon.projections.models import ProjectionState

    with system_scope():
        rebuild()
    with organization_scope(world.a.org.id):
        состояния = list(ProjectionState.objects.values())
    поля = {k for s in состояния for k in s}
    assert поля <= {"name", "last_event_id", "rebuilt_at"}
