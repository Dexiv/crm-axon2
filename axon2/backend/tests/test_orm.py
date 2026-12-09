"""Обходы фильтра тенанта на уровне ORM.

Менеджер подставляет организацию в `get_queryset`. Всё, что идёт мимо `get_queryset`
(`_base_manager`, `refresh_from_db`, `save` с готовым pk, `bulk_create` с upsert,
экземпляр, собранный вручную), фильтра не получает. Django использует `_base_manager`
для прямых связей, для обновления строки внутри `save()` и для каскадов, а у тенантных
моделей он смотрит на `all_objects` без фильтра.

Обозначения в названиях:
  ISO-O*  обходы и записи через ORM,
  «[известный пробел]»  путь, о котором модуль `tenancy.py` прямо говорит, что его не
  защищает и отдаёт линтеру. Тест красный, пока рантайм не закрыт: линтер не видит
  `connection.cursor()`, `raw()` и код, который его обошёл.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.db import connection, transaction
from django.db.models import Count, Q
from django.db.models.deletion import ProtectedError
from django.utils import timezone

from axon.core.events.models import EventLog
from axon.core.tenancy import TenantMismatch, organization_scope, system_scope
from axon.organizations.models import Organization, User
from axon.projections.models import DialogListItem, RequestListItem
from tests.conftest import rows_in_db

pytestmark = pytest.mark.django_db

МОДЕЛИ = [RequestListItem, DialogListItem, EventLog]


def _чужие_pk(model, tenant):
    return [r.pk for r in rows_in_db(model, organization_id=tenant.org.id)]


def _новая_заявка(org_id, **extra):
    now = timezone.now()
    values = dict(
        organization_id=org_id,
        aggregate_id=uuid.uuid4(),
        status="new",
        number=extra.pop("number", 50_000 + uuid.uuid4().int % 10_000),
        fields={},
        created_at=now,
        updated_at=now,
    )
    values.update(extra)
    return RequestListItem(**values)


# ---------------------------------------------------------------------------
# Чтение: values(), aggregate(), count(), соединения внутри filter
# ---------------------------------------------------------------------------

СПОСОБЫ_ЧТЕНИЯ = {
    "all": lambda M, me, other, pks: {o.organization_id for o in M.objects.all()},
    "values_list": lambda M, me, other, pks: set(
        M.objects.values_list("organization_id", flat=True)
    ),
    "values": lambda M, me, other, pks: {
        d["organization_id"] for d in M.objects.values("organization_id", "aggregate_id")
    },
    "values_distinct": lambda M, me, other, pks: {
        d["organization_id"] for d in M.objects.values("organization_id").distinct()
    },
    "annotate_count": lambda M, me, other, pks: {
        d["organization_id"]
        for d in M.objects.values("organization_id").annotate(n=Count("pk"))
    },
    "фильтр_по_чужой_организации": lambda M, me, other, pks: {
        o.organization_id for o in M.objects.filter(organization_id=other.org.id)
    },
    "or_с_чужой_организацией": lambda M, me, other, pks: {
        o.organization_id
        for o in M.objects.filter(Q(organization_id=other.org.id) | Q(pk__gt=0))
    },
    "exclude_своей": lambda M, me, other, pks: {
        o.organization_id for o in M.objects.exclude(organization_id=me.org.id)
    },
    "pk_in_чужих": lambda M, me, other, pks: {
        o.organization_id for o in M.objects.filter(pk__in=pks)
    },
    "in_bulk_чужих": lambda M, me, other, pks: {
        o.organization_id for o in M.objects.in_bulk(pks).values()
    },
    "extra_where": lambda M, me, other, pks: {
        o.organization_id for o in M.objects.extra(where=["1=1"])
    },
    "order_by_random": lambda M, me, other, pks: {
        o.organization_id for o in M.objects.order_by("?")
    },
    "iterator": lambda M, me, other, pks: {
        o.organization_id for o in M.objects.iterator(chunk_size=3)
    },
    "соединение_организация_по_имени": lambda M, me, other, pks: {
        o.organization_id for o in M.objects.filter(organization__name__startswith="Организация")
    },
    "соединение_организация_пользователи": lambda M, me, other, pks: {
        o.organization_id for o in M.objects.filter(organization__users__role="admin")
    },
    "организация_in_все_организации": lambda M, me, other, pks: {
        o.organization_id for o in M.objects.filter(organization__in=Organization.objects.all())
    },
    "подзапрос_по_журналу": lambda M, me, other, pks: {
        o.organization_id
        for o in M.objects.filter(aggregate_id__in=EventLog.objects.values("aggregate_id"))
    },
    "select_related_организация": lambda M, me, other, pks: {
        o.organization.id for o in M.objects.select_related("organization")
    },
    "prefetch_related_организация": lambda M, me, other, pks: {
        o.organization.id for o in M.objects.prefetch_related("organization")
    },
}


@pytest.mark.parametrize("model", МОДЕЛИ, ids=lambda m: m.__name__)
@pytest.mark.parametrize("способ", sorted(СПОСОБЫ_ЧТЕНИЯ))
def test_iso_o01_ни_одна_форма_выборки_не_возвращает_чужую_организацию(world, model, способ):
    for me, other in ((world.a, world.b), (world.b, world.a)):
        pks = _чужие_pk(model, other)
        assert pks, "контроль: у другой организации есть строки"
        with organization_scope(me.org.id):
            увидели = СПОСОБЫ_ЧТЕНИЯ[способ](model, me, other, pks)
        assert увидели <= {me.org.id}, (
            f"{model.__name__}: способ {способ} из организации {me.label} "
            f"вернул строки организаций {sorted(map(str, увидели))}"
        )


@pytest.mark.parametrize("model", МОДЕЛИ, ids=lambda m: m.__name__)
def test_iso_o02_счётчики_и_агрегаты_считают_только_свою_организацию(world, model):
    for me in (world.a, world.b):
        ожидается = len(rows_in_db(model, organization_id=me.org.id))
        чужой_pk = _чужие_pk(model, world.other(me))[0]
        with organization_scope(me.org.id):
            assert model.objects.count() == ожидается
            assert model.objects.aggregate(n=Count("pk"))["n"] == ожидается
            assert len(model.objects.values()) == ожидается
            assert model.objects.exists()
            assert not model.objects.filter(organization_id=world.other(me).org.id).exists()
            with pytest.raises(model.DoesNotExist):
                model.objects.get(pk=чужой_pk)


# ---------------------------------------------------------------------------
# Запись: чужая организация при создании и смена организации существующего
# ---------------------------------------------------------------------------

def чужая_организация(pk) -> Organization:
    """Объект чужой организации, полученный ВНЕ контекста тенанта.

    Изнутри контекста его уже не прочитать: политика базы на справочнике
    организаций этого не даёт, и это правильно. Но попытку записи с таким объектом
    всё равно надо проверять: в настоящем дефекте объект приходит из другого места —
    из кеша, из задачи очереди, из соседнего обработчика — и попадает в запись,
    выполняемую внутри контекста. Получаем его так же: заранее, снаружи.
    """
    with system_scope():
        return Organization.objects.get(pk=pk)


СОЗДАНИЕ = {
    "create_organization_id": lambda b, org_b: RequestListItem.objects.create(**_поля(b)),
    "create_organization": lambda b, org_b: RequestListItem.objects.create(
        **{
            **{k: v for k, v in _поля(b).items() if k != "organization_id"},
            "organization": org_b,
        }
    ),
    "save": lambda b, org_b: _новая_заявка(b).save(),
    "save_force_insert": lambda b, org_b: _новая_заявка(b).save(force_insert=True),
    "bulk_create_одна": lambda b, org_b: RequestListItem.objects.bulk_create(
        [_новая_заявка(b)]
    ),
    "get_or_create": lambda b, org_b: RequestListItem.objects.get_or_create(
        aggregate_id=uuid.uuid4(), defaults=_поля(b, без_ид=True)
    ),
    "update_or_create": lambda b, org_b: RequestListItem.objects.update_or_create(
        aggregate_id=uuid.uuid4(), defaults=_поля(b, без_ид=True)
    ),
}


def _поля(org_id, без_ид=False):
    now = timezone.now()
    values = dict(
        organization_id=org_id,
        aggregate_id=uuid.uuid4(),
        status="new",
        number=60_000 + uuid.uuid4().int % 10_000,
        fields={},
        created_at=now,
        updated_at=now,
    )
    if без_ид:
        values.pop("aggregate_id")
    return values


@pytest.mark.parametrize("способ", sorted(СОЗДАНИЕ))
def test_iso_o03_создание_объекта_с_чужой_организацией_отвергается(world, способ):
    до_b = len(rows_in_db(RequestListItem, organization_id=world.b.org.id))
    до_a = len(rows_in_db(RequestListItem, organization_id=world.a.org.id))
    org_b = чужая_организация(world.b.org.id)
    with organization_scope(world.a.org.id):
        with pytest.raises(TenantMismatch):
            СОЗДАНИЕ[способ](world.b.org.id, org_b)
    assert len(rows_in_db(RequestListItem, organization_id=world.b.org.id)) == до_b
    assert len(rows_in_db(RequestListItem, organization_id=world.a.org.id)) == до_a


def test_iso_o04_bulk_create_со_смесью_своих_и_чужих_не_пишет_ничего(world):
    до = len(rows_in_db(RequestListItem))
    with organization_scope(world.a.org.id):
        with pytest.raises(TenantMismatch):
            RequestListItem.objects.bulk_create(
                [
                    _новая_заявка(world.a.org.id, number=70_001),
                    _новая_заявка(world.b.org.id, number=70_002),
                ]
            )
    assert len(rows_in_db(RequestListItem)) == до


СМЕНА_ОРГАНИЗАЦИИ = {
    "присвоить_и_save": lambda o, org_b, qs, объект_b: (
        setattr(o, "organization_id", org_b),
        o.save(),
    ),
    "присвоить_объект_и_save": lambda o, org_b, qs, объект_b: (
        setattr(o, "organization", объект_b),
        o.save(),
    ),
    "save_update_fields": lambda o, org_b, qs, объект_b: (
        setattr(o, "organization_id", org_b),
        o.save(update_fields=["organization"]),
    ),
    "queryset_update_organization": lambda o, org_b, qs, объект_b: qs.update(
        organization_id=org_b
    ),
    "queryset_update_объект": lambda o, org_b, qs, объект_b: qs.update(
        organization=объект_b
    ),
    "bulk_update": lambda o, org_b, qs, объект_b: (
        setattr(o, "organization_id", org_b),
        RequestListItem.objects.bulk_update([o], ["organization"]),
    ),
    "update_or_create_defaults": lambda o, org_b, qs, объект_b: (
        RequestListItem.objects.update_or_create(pk=o.pk, defaults={"organization_id": org_b})
    ),
}


@pytest.mark.parametrize("способ", sorted(СМЕНА_ОРГАНИЗАЦИИ))
def test_iso_o05_смена_организации_существующего_объекта_отвергается(world, способ):
    pk = _чужие_pk(RequestListItem, world.a)[0]
    объект_b = чужая_организация(world.b.org.id)
    with organization_scope(world.a.org.id):
        объект = RequestListItem.objects.get(pk=pk)
        with pytest.raises(TenantMismatch):
            # savepoint нужен: `bulk_update` открывает atomic без savepoint и после
            # исключения помечает внешнюю транзакцию как непригодную
            with transaction.atomic():
                СМЕНА_ОРГАНИЗАЦИИ[способ](
                    объект,
                    world.b.org.id,
                    RequestListItem.objects.filter(pk=pk),
                    объект_b,
                )
    assert rows_in_db(RequestListItem, pk=pk)[0].organization_id == world.a.org.id


def test_iso_o06_массовые_операции_с_чужими_идентификаторами_не_трогают_чужое(world):
    """ISO-13 на уровне ORM: десять идентификаторов, три из них чужие."""
    свои = _чужие_pk(RequestListItem, world.a)[:7]
    чужие = _чужие_pk(RequestListItem, world.b)[:3]
    чужие_до = [(r.pk, r.status, r.organization_id) for r in rows_in_db(RequestListItem, pk__in=чужие)]
    # экземпляр чужой строки, добытый где-то ещё (например в воркере), и массовое
    # обновление по нему из чужого контекста
    чужой_экземпляр = rows_in_db(RequestListItem, pk=чужие[0])[0]
    with organization_scope(world.a.org.id):
        assert RequestListItem.objects.filter(pk__in=свои + чужие).update(status="cancelled") == 7
    чужой_экземпляр.status = "cancelled"
    with organization_scope(world.a.org.id):
        assert RequestListItem.objects.bulk_update([чужой_экземпляр], ["status"]) == 0
        RequestListItem.objects.filter(pk__in=свои + чужие).delete()
    assert [
        (r.pk, r.status, r.organization_id) for r in rows_in_db(RequestListItem, pk__in=чужие)
    ] == чужие_до


# ---------------------------------------------------------------------------
# Пути мимо менеджера: _base_manager, готовый pk, upsert, ручной экземпляр
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model", [RequestListItem, DialogListItem], ids=lambda m: m.__name__)
def test_iso_o07_save_с_чужим_pk_не_захватывает_чужую_строку(world, model):
    """`save()` с готовым pk сначала делает UPDATE по `_base_manager`, а он без
    фильтра организации. Объект, собранный с pk строки B и организацией A, пишет
    поверх строки B и переносит её в A."""
    жертва = rows_in_db(model, organization_id=world.b.org.id)[0]
    до = (жертва.organization_id, жертва.aggregate_id, жертва.created_at)
    now = timezone.now()
    общие = dict(aggregate_id=uuid.uuid4(), created_at=now, updated_at=now)
    if model is RequestListItem:
        захват = RequestListItem(pk=жертва.pk, status="захвачена", number=88_888, fields={}, **общие)
    else:
        захват = DialogListItem(pk=жертва.pk, channel="захвачен", **общие)
    with organization_scope(world.a.org.id):
        try:
            with transaction.atomic():
                захват.save()
        except Exception:  # noqa: BLE001 — отказ допустим, молчаливый захват нет
            pass
    после = rows_in_db(model, pk=жертва.pk)[0]
    assert (после.organization_id, после.aggregate_id, после.created_at) == до, (
        f"{model.__name__}: строка организации B (pk={жертва.pk}) перезаписана "
        f"из организации A, теперь принадлежит {после.organization_id}"
    )


def test_iso_o08_bulk_create_upsert_не_захватывает_чужую_строку(world):
    """`bulk_create(update_conflicts=True)` с pk чужой строки: ON CONFLICT DO UPDATE
    переносит строку B в организацию A. Охрана `bulk_create` смотрит только на
    `organization_id` вставляемого объекта (он свой), конфликт по pk она не видит."""
    жертва = rows_in_db(RequestListItem, organization_id=world.b.org.id)[0]
    до = (жертва.organization_id, жертва.status)
    захват = _новая_заявка(world.a.org.id, pk=жертва.pk, status="захвачена", number=99_001)
    with organization_scope(world.a.org.id):
        try:
            with transaction.atomic():
                RequestListItem.objects.bulk_create(
                    [захват],
                    update_conflicts=True,
                    unique_fields=["id"],
                    update_fields=["organization", "status", "aggregate_id", "number"],
                )
        except Exception:  # noqa: BLE001
            pass
    после = rows_in_db(RequestListItem, pk=жертва.pk)[0]
    assert (после.organization_id, после.status) == до, (
        f"Строка организации B (pk={жертва.pk}) перенесена в {после.organization_id}"
    )


def test_iso_o09_refresh_from_db_не_читает_чужую_строку_по_pk(world):
    """`refresh_from_db()` берёт строку через `_base_manager`. Экземпляр с pk чужой
    строки заполняется её данными, включая канарейку."""
    жертва = rows_in_db(RequestListItem, organization_id=world.b.org.id)[0]
    пустышка = RequestListItem(pk=жертва.pk)
    with organization_scope(world.a.org.id):
        try:
            with transaction.atomic():
                пустышка.refresh_from_db()
        except RequestListItem.DoesNotExist:
            return
    pytest.fail(
        "refresh_from_db() в организации A загрузил строку организации B: "
        f"{пустышка.organization_id}, поля {пустышка.fields}"
    )


@pytest.mark.parametrize("model", [RequestListItem, DialogListItem], ids=lambda m: m.__name__)
def test_iso_o10_delete_экземпляра_с_чужим_pk_не_удаляет_чужую_строку(world, model):
    """`Model(pk=...).delete()` удаляет по первичному ключу мимо менеджера."""
    жертва = rows_in_db(model, organization_id=world.b.org.id)[0]
    with organization_scope(world.a.org.id):
        try:
            with transaction.atomic():
                model(pk=жертва.pk).delete()
        except Exception:  # noqa: BLE001
            pass
    assert rows_in_db(model, pk=жертва.pk), (
        f"{model.__name__}: строка организации B (pk={жертва.pk}) удалена из организации A"
    )


# ---------------------------------------------------------------------------
# Каскады и защита удаления организации
# ---------------------------------------------------------------------------


def test_iso_o11_удаление_организации_защищено_и_не_каскадирует_на_данные(world):
    """`Organization.delete()` собирает связанное через `_base_manager`, то есть
    видит данные всех организаций. Защита `PROTECT` обязана сработать и в чужом
    контексте, и без контекста."""
    до = len(rows_in_db(RequestListItem, organization_id=world.b.org.id))

    # Вне контекста отказ даёт `PROTECT`: сборщик видит строки всех организаций.
    with pytest.raises(ProtectedError):
        with transaction.atomic():
            world.b.org.delete()

    # Изнутри чужой организации отказ приходит раньше и по другой причине — как
    # нарушение границы тенанта. Так и должно быть: дать сборщику обзор поверх
    # тенантов значило бы повысить доступ, а не дать — значило бы, что у организации
    # без данных удаление чужой записи прошло бы молча и успешно.
    with organization_scope(world.a.org.id):
        with pytest.raises((ProtectedError, TenantMismatch)):
            with transaction.atomic():
                world.b.org.delete()
    assert len(rows_in_db(RequestListItem, organization_id=world.b.org.id)) == до
    assert Organization.objects.filter(pk=world.b.org.id).exists()


def test_iso_o12_организация_только_с_проекциями_тоже_защищена_от_удаления(world):
    """Нет пользователей, нет событий, есть одна строка проекции: каскад по
    скрытой обратной связи (`related_name="+"`) не должен её молча снести."""
    org_c = Organization.objects.create(
        name="Организация C", slug=f"iso-c-{uuid.uuid4().hex[:6]}", widget_key=uuid.uuid4().hex
    )
    with system_scope():
        RequestListItem.objects.create(
            organization=org_c,
            aggregate_id=uuid.uuid4(),
            status="new",
            number=1,
            fields={},
            created_at=timezone.now(),
            updated_at=timezone.now() - timedelta(seconds=1),
        )
    with pytest.raises(ProtectedError):
        with transaction.atomic():
            org_c.delete()
    assert rows_in_db(RequestListItem, organization_id=org_c.id)


# ---------------------------------------------------------------------------
# Известные пробелы: путь описан в tenancy.py как «ловит линтер»
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("model", МОДЕЛИ, ids=lambda m: m.__name__)
def test_iso_o13_известный_пробел_all_objects_внутри_организации_не_отдаёт_чужое(world, model):
    """[известный пробел] `all_objects` вообще не имеет фильтра. Внутри контекста
    организации он отдаёт все организации: единственная преграда это линтер."""
    with organization_scope(world.a.org.id):
        увидели = {o.organization_id for o in model.all_objects.all()}
    assert увидели <= {world.a.org.id}, (
        f"all_objects в организации A вернул организации {sorted(map(str, увидели))}"
    )


def test_iso_o14_известный_пробел_raw_внутри_организации_не_отдаёт_чужое(world):
    """[известный пробел] `Manager.raw()` не использует `get_queryset`."""
    with organization_scope(world.a.org.id):
        увидели = {o.organization_id for o in RequestListItem.objects.raw("SELECT * FROM proj_request_list")}
    assert увидели <= {world.a.org.id}, (
        f"raw() в организации A вернул организации {sorted(map(str, увидели))}"
    )


def test_iso_o15_известный_пробел_справочник_пользователей_внутри_организации_только_свой(world):
    """[известный пробел] `User` намеренно не тенантный, проверка «в сервисах»,
    которых пока нет. Любой код в контексте A перечисляет сотрудников B."""
    with organization_scope(world.a.org.id):
        организации = set(User.objects.values_list("organization_id", flat=True))
    assert организации <= {world.a.org.id}, (
        f"User.objects внутри организации A видит пользователей организаций {sorted(map(str, организации))}"
    )


def test_iso_o16_известный_пробел_справочник_организаций_внутри_организации_только_свой(world):
    """[известный пробел] `Organization.objects` отдаёт все организации с их
    `widget_key` (публичный ключ виджета, К-12) любому коду в контексте A."""
    with organization_scope(world.a.org.id):
        видно = set(Organization.objects.values_list("pk", flat=True))
    assert видно <= {world.a.org.id}, f"Видно организаций: {len(видно)}"


def test_iso_o17_на_тенантных_таблицах_включена_защита_строк_на_уровне_базы(world):
    """Все пути выше сходятся в одном: фильтр живёт только в Python. Последний рубеж
    это политики построчной защиты PostgreSQL (RLS) по `current_setting('app.org')`.
    Контракты их не требуют, поэтому это замечание о глубине защиты."""
    with connection.cursor() as cur:
        cur.execute(
            "SELECT relname, relrowsecurity FROM pg_class "
            "WHERE relname IN ('event_log', 'proj_request_list', 'proj_dialog_list')"
        )
        состояние = dict(cur.fetchall())
    выключено = sorted(name for name, включено in состояние.items() if not включено)
    assert not выключено, f"RLS выключен на таблицах: {выключено}"


def test_iso_o18_каждая_тенантная_таблица_защищена_построчно(world):
    """Сторож обязательства: новая тенантная таблица без политики валит прогон.

    Таблицы не перечислены списком нарочно — список пришлось бы помнить, а
    забытая строка в нём и есть та ошибка, которую тест должен ловить. Вместо
    списка таблицы ищутся по колонке `organization_id`: если она есть, в таблице
    лежат данные тенанта, и политика обязательна (ADR-0023).
    """
    with connection.cursor() as cur:
        cur.execute(
            "SELECT c.relname, c.relrowsecurity, c.relforcerowsecurity "
            "FROM information_schema.columns k "
            "JOIN pg_class c ON c.relname = k.table_name "
            "JOIN pg_namespace n ON n.oid = c.relnamespace AND n.nspname = 'public' "
            "WHERE k.column_name = 'organization_id' AND k.table_schema = 'public' "
            "AND c.relkind = 'r'"
        )
        таблицы = {имя: (включено, принудительно) for имя, включено, принудительно in cur.fetchall()}

    assert таблицы, "контроль не пройден: тенантных таблиц не найдено вообще"

    без_защиты = sorted(имя for имя, (вкл, _) in таблицы.items() if not вкл)
    assert not без_защиты, (
        f"Тенантные таблицы без построчной защиты: {без_защиты}. "
        f"Включите политику миграцией через axon.core.rls (ADR-0023)"
    )

    без_принуждения = sorted(имя for имя, (_, прин) in таблицы.items() if not прин)
    assert not без_принуждения, (
        f"На таблицах нет FORCE ROW LEVEL SECURITY: {без_принуждения}. "
        f"Без него владелец таблицы политике не подчиняется"
    )
