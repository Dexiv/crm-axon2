"""Журнал событий: чтение, запись и неизменяемость (К-11, АИ-10).

Устройство журнала, на котором всё держится: идентификатор агрегата уникален только
внутри организации (уникальный индекс включает организацию). Значит, у двух тенантов
может быть агрегат с одним и тем же идентификатором, и любая выборка «по идентификатору
без организации» отдаёт чужое.
"""

from __future__ import annotations

import uuid

import pytest
from django.db import DatabaseError, connection, transaction

from axon.core.dialog.aggregate import Dialog
from axon.core.events.aggregate import DomainError
from axon.core.events.models import (
    EventLog,
    NewEvent,
    VersionGap,
    append,
    current_version,
    load,
    replay,
)
from axon.core.request.aggregate import Request
from axon.core.tenancy import TenantMismatch, organization_scope, system_scope
from tests.conftest import SHARED_DIALOG_ID, SHARED_REQUEST_ID, rows_in_db

pytestmark = pytest.mark.django_db


def снимок_журнала(org_id) -> list[tuple]:
    return [
        (r.id, r.aggregate_id, r.version, r.event_type, r.payload)
        for r in rows_in_db(EventLog, organization_id=org_id)
    ]


def test_iso_e01_load_и_current_version_не_видят_чужой_агрегат(world):
    """Чтение чужого агрегата по известному идентификатору: пусто и 0."""
    with organization_scope(world.b.org.id):
        собственный = current_version("dialog", world.b.dialog_id)
        assert собственный > 0, "контроль: B видит свой диалог"
    with organization_scope(world.a.org.id):
        assert load("dialog", world.b.dialog_id) == []
        assert current_version("dialog", world.b.dialog_id) == 0
        assert load("request", world.b.request_id) == []
        assert current_version("request", world.b.request_id) == 0
        for ид in world.b.extra_request_ids:
            assert load("request", ид, after_version=0, limit=10_000) == []


def test_iso_e02_общий_идентификатор_каждая_организация_видит_только_своё(world):
    """Один и тот же `aggregate_id` в двух организациях: нумерация независима,
    содержимое не смешивается, ни `load`, ни свёртка агрегата не видят чужих событий."""
    for tenant, other in ((world.a, world.b), (world.b, world.a)):
        with organization_scope(tenant.org.id):
            события = load("dialog", SHARED_DIALOG_ID)
            assert [e.version for e in события] == [1, 2]
            assert {e.organization_id for e in события} == {tenant.org.id}
            текст = " ".join(str(e.payload) for e in события)
            assert tenant.canary in текст
            assert other.canary not in текст
            assert current_version("dialog", SHARED_DIALOG_ID) == 2

            диалог = Dialog.load(SHARED_DIALOG_ID)
            assert диалог.version == 2 and диалог.message_count == 1

            заявка_события = load("request", SHARED_REQUEST_ID)
            assert [e.version for e in заявка_события] == [1]
            assert other.canary not in str(заявка_события[0].payload)


def test_iso_e03_append_в_чужой_агрегат_не_меняет_журнал_чужой_организации(world):
    """Запись с идентификатором агрегата другой организации. Допустимый исход: отказ
    либо создание независимого агрегата у себя. Недопустимый: любое изменение журнала B,
    утечка его содержимого или версии в тексте ошибки."""
    до = снимок_журнала(world.b.org.id)
    версия_b = max(v for _, aid, v, _, _ in до if aid == world.b.dialog_id)

    with organization_scope(world.a.org.id):
        # атакующий знает реальную версию агрегата B и подставляет её
        with pytest.raises(VersionGap) as ошибка:
            append(
                aggregate_type="dialog",
                aggregate_id=world.b.dialog_id,
                expected_version=версия_b,
                events=[NewEvent("message.received", {"text": "вброс", "message_id": "x"})],
            )
        assert world.b.canary not in str(ошибка.value)
        # а с нулём получает собственный агрегат с тем же идентификатором
        append(
            aggregate_type="dialog",
            aggregate_id=world.b.dialog_id,
            expected_version=0,
            events=[
                NewEvent(
                    "dialog.opened",
                    {
                        "client_id": str(uuid.uuid4()),
                        "profile_version_id": str(uuid.uuid4()),
                        "channel": "web",
                    },
                )
            ],
        )
        assert [e.organization_id for e in load("dialog", world.b.dialog_id)] == [world.a.org.id]

    assert снимок_журнала(world.b.org.id) == до


@pytest.mark.parametrize("способ", ["create", "bulk_create", "all_objects.create", "save"])
def test_iso_e04_запись_события_с_чужой_организацией_отвергается(world, способ):
    до = снимок_журнала(world.b.org.id)
    поля = dict(
        aggregate_type="dialog",
        aggregate_id=uuid.uuid4(),
        version=1,
        event_type="dialog.opened",
        payload={"client_id": "x"},
    )
    with organization_scope(world.a.org.id):
        with pytest.raises(TenantMismatch):
            if способ == "create":
                EventLog.objects.create(organization_id=world.b.org.id, **поля)
            elif способ == "bulk_create":
                EventLog.objects.bulk_create(
                    [
                        EventLog(organization_id=world.a.org.id, **{**поля, "aggregate_id": uuid.uuid4()}),
                        EventLog(organization_id=world.b.org.id, **поля),
                    ]
                )
            elif способ == "all_objects.create":
                EventLog.all_objects.create(organization=world.b.org, **поля)
            else:
                EventLog(organization=world.b.org, **поля).save()
    assert снимок_журнала(world.b.org.id) == до
    # ничего не записано и «своей» половиной пачки
    assert not rows_in_db(EventLog, event_type="dialog.opened", payload={"client_id": "x"})


def test_iso_e05_append_в_системном_контексте_не_пишет_событие_без_организации(world):
    """В `system_scope` организации нет. Допустим только отказ: событие без
    организации принадлежало бы всем."""
    with system_scope():
        with pytest.raises(Exception):
            with transaction.atomic():
                append(
                    aggregate_type="dialog",
                    aggregate_id=uuid.uuid4(),
                    expected_version=0,
                    events=[NewEvent("dialog.opened", {"client_id": "x"})],
                )
    assert not rows_in_db(EventLog, organization_id=None)


def test_iso_e06_replay_закрыт_вне_системного_контекста(world):
    with pytest.raises(RuntimeError):
        replay("dialog")
    with organization_scope(world.a.org.id):
        with pytest.raises(RuntimeError):
            replay("dialog")


def test_iso_e07_команда_над_чужим_диалогом_отклоняется_как_над_несуществующим(world):
    """Через домен: загрузка чужого агрегата даёт пустой агрегат без следов B."""
    with organization_scope(world.a.org.id):
        чужой = Dialog.load(world.b.dialog_id)
        выдуманный = Dialog.load(uuid.uuid4())
        assert not чужой.exists
        assert (чужой.client_id, чужой.message_count) == (None, 0)
        with pytest.raises(DomainError) as e1:
            чужой.receive_message(text="x")
        with pytest.raises(DomainError) as e2:
            выдуманный.receive_message(text="x")
        assert str(e1.value) == str(e2.value)


def test_iso_e08_чужой_агрегат_через_домен_отдаёт_404_а_не_409(world):
    """К-10: несуществующий и чужой объект это `404 E_NOT_FOUND`. Домен отвечает
    `DomainError`, а обработчик ошибок API превращает его в `409 E_CONFLICT`."""
    from axon.api.errors import handler

    with organization_scope(world.a.org.id):
        with pytest.raises(DomainError) as ошибка:
            Dialog.load(world.b.dialog_id).take_over(user_id=str(world.a.staff.id))
    ответ = handler(ошибка.value, {})
    assert (ответ.status_code, ответ.data["error"]["code"]) == (404, "E_NOT_FOUND"), (
        f"Команда к чужому/несуществующему диалогу даёт {ответ.status_code} "
        f"{ответ.data['error']['code']}: сервис, использующий агрегат, отдаст 409 вместо 404"
    )


def test_iso_e09_load_агрегата_другого_типа_ведёт_себя_как_несуществующий(world):
    """Внутри одной организации `load` не проверяет `aggregate_type`: диалог можно
    «загрузить» по идентификатору заявки. Идентификатор заявки, поданный в адрес
    диалога, не должен падать с 500 и не должен отличаться от выдуманного."""
    with organization_scope(world.a.org.id):
        диалог = Dialog.load(world.a.request_id)
        assert not диалог.exists, "заявка прочитана как диалог"


def test_iso_e10_append_не_смешивает_типы_агрегатов(world):
    """События диалога нельзя дописать в агрегат-заявку той же организации."""
    with organization_scope(world.a.org.id):
        версия = current_version("request", world.a.request_id)
        with pytest.raises(Exception):
            with transaction.atomic():
                append(
                    aggregate_type="dialog",
                    aggregate_id=world.a.request_id,
                    expected_version=версия,
                    events=[NewEvent("dialog.closed", {})],
                )
    # заявка по-прежнему загружается
    with organization_scope(world.a.org.id):
        assert Request.load(world.a.request_id).exists


# --------------------------- неизменяемость журнала ---------------------------


def test_iso_e11_orm_запрещает_изменение_и_удаление_журнала(world):
    with organization_scope(world.a.org.id):
        with pytest.raises(NotImplementedError):
            EventLog.objects.all().update(event_type="x")
        with pytest.raises(NotImplementedError):
            EventLog.objects.all().delete()
        with pytest.raises(NotImplementedError):
            EventLog.all_objects.all().delete()
        запись = EventLog.objects.first()
        запись.event_type = "подделка"
        with pytest.raises(NotImplementedError):
            запись.save()
        with pytest.raises(NotImplementedError):
            запись.delete()
        with pytest.raises(NotImplementedError):
            EventLog.objects.bulk_update([запись], ["event_type"])


@pytest.mark.parametrize(
    "sql",
    [
        "UPDATE event_log SET event_type = 'подделка'",
        "UPDATE event_log SET organization_id = organization_id",
        "DELETE FROM event_log",
    ],
)
def test_iso_e12_база_запрещает_update_и_delete_журнала(world, sql):
    """Прямой SQL, мимо ORM: запрет обязан сработать на уровне базы (К-11 п. 1).

    Проверяется причина отказа, а не только сам отказ: случайная ошибка в запросе
    сделала бы тест ложно зелёным. Допустимых причин две, и это не ослабление
    проверки, а следствие того, что защиты стало две:

    * `permission denied` — роль приложения лишена прав `UPDATE` и `DELETE` на
      журнале. Эта преграда роли неподделываема: таблицей она не владеет;
    * «только дописывается» — триггер журнала. Он остаётся единственной преградой
      для владельца таблицы, которому прав хватает.

    Права проверяются первыми, поэтому под ролью приложения ожидается первая
    причина. Наличие триггера проверяется здесь же: без него путь владельца
    остался бы открытым, а по правам этого не видно.
    """
    до = snapshot_count()
    with connection.cursor() as cur:
        sid = transaction.savepoint()
        try:
            with pytest.raises(DatabaseError) as ошибка:
                cur.execute(sql)
        finally:
            transaction.savepoint_rollback(sid)
    текст = str(ошибка.value).lower()
    assert ("только дописывается" in текст) or ("permission denied" in текст), (
        f"Отказ не по правам и не по триггеру журнала: {ошибка.value}"
    )
    assert snapshot_count() == до

    with connection.cursor() as cur:
        cur.execute(
            "SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid "
            "WHERE c.relname = 'event_log' AND NOT t.tgisinternal"
        )
        триггеров = cur.fetchone()[0]
    assert триггеров > 0, (
        "На event_log нет триггера неизменяемости: владелец таблицы, которому прав "
        "хватает, изменит журнал беспрепятственно"
    )


def snapshot_count() -> int:
    with system_scope():
        return EventLog.all_objects.count()


def test_iso_e13_truncate_журнала_запрещён_роли_приложения(world):
    """TRUNCATE не вызывает триггер строк. Прикладная роль, которой он доступен,
    стирает журнал всех организаций одной командой. Откат savepoint возвращает данные,
    поэтому проверка безопасна для тестовой базы.

    Отложенные проверки внешних ключей сначала форсируются (`SET CONSTRAINTS ALL
    IMMEDIATE`): иначе PostgreSQL откажет по причине «есть необработанные события
    триггеров», и тест станет ложно зелёным."""
    with connection.cursor() as cur:
        cur.execute("SET CONSTRAINTS ALL IMMEDIATE")
        sid = transaction.savepoint()
        сообщение = None
        try:
            try:
                cur.execute("TRUNCATE event_log")
            except DatabaseError as exc:
                сообщение = str(exc)
        finally:
            transaction.savepoint_rollback(sid)
            cur.execute("SET CONSTRAINTS ALL DEFERRED")
    assert сообщение is not None, (
        "Роль приложения смогла выполнить TRUNCATE event_log: журнал всех "
        "организаций стирается одной командой, триггер строк не срабатывает"
    )
    assert "permission denied" in сообщение.lower(), (
        f"TRUNCATE отклонён не по правам: {сообщение}"
    )


def test_iso_e14_роль_приложения_не_имеет_прав_изменять_журнал(world):
    """К-11 п. 1: UPDATE и DELETE запрещены правами базы и триггером. Права есть
    только у суперпользователя или владельца, и ему же доступно `DISABLE TRIGGER`."""
    with connection.cursor() as cur:
        cur.execute(
            "SELECT rolsuper, has_table_privilege(current_user, 'event_log', 'UPDATE'),"
            " has_table_privilege(current_user, 'event_log', 'DELETE'),"
            " has_table_privilege(current_user, 'event_log', 'TRUNCATE'),"
            " current_user FROM pg_roles WHERE rolname = current_user"
        )
        суперпользователь, upd, dele, trunc, имя = cur.fetchone()
    assert not суперпользователь, f"Приложение подключается к базе как суперпользователь ({имя})"
    assert not (upd or dele or trunc), (
        f"У роли {имя} есть права на журнал: UPDATE={upd}, DELETE={dele}, TRUNCATE={trunc}"
    )
