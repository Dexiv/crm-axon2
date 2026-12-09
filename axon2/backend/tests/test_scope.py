"""Контекст организации: как его получить, подменить и потерять.

ISO-C*: без контекста выборка обязана падать громко (АИ-10), контекст нельзя
повысить до «всех организаций» ни из слоя представления, ни вложенным входом, а между
запросами и потоками он не должен протекать.
"""

from __future__ import annotations

import threading
import uuid

import pytest
from django.db import connection
from django.db.models import Count

from axon.core.dialog.aggregate import Dialog
from axon.core.events.models import EventLog, NewEvent, append, current_version, load
from axon.core.tenancy import (
    TenantContextMissing,
    get_current_organization_id,
    organization_scope,
    system_scope,
)
from axon.infra.middleware import TenantContextMiddleware
from axon.projections.models import DialogListItem, RequestListItem

pytestmark = pytest.mark.django_db

ЧУЖОЙ_ИД = uuid.uuid4()

ЧТЕНИЕ_БЕЗ_КОНТЕКСТА = {
    "all": lambda: list(RequestListItem.objects.all()),
    "filter": lambda: list(RequestListItem.objects.filter(status="new")),
    "get": lambda: RequestListItem.objects.get(pk=1),
    "count": lambda: RequestListItem.objects.count(),
    "exists": lambda: RequestListItem.objects.exists(),
    "first": lambda: RequestListItem.objects.first(),
    "values": lambda: list(RequestListItem.objects.values("fields")),
    "values_list": lambda: list(RequestListItem.objects.values_list("pk", flat=True)),
    "aggregate": lambda: RequestListItem.objects.aggregate(n=Count("pk")),
    "none": lambda: RequestListItem.objects.none(),
    "in_bulk": lambda: RequestListItem.objects.in_bulk([1, 2]),
    "диалоги": lambda: list(DialogListItem.objects.all()),
    "журнал": lambda: list(EventLog.objects.all()),
    "load": lambda: load("dialog", ЧУЖОЙ_ИД),
    "current_version": lambda: current_version("dialog", ЧУЖОЙ_ИД),
    "Dialog.load": lambda: Dialog.load(ЧУЖОЙ_ИД),
}


@pytest.mark.parametrize("операция", sorted(ЧТЕНИЕ_БЕЗ_КОНТЕКСТА))
def test_iso_c01_чтение_без_контекста_организации_падает_громко(world, операция):
    """Выборка вне `organization_scope` не должна вернуть ни одной строки."""
    assert get_current_organization_id() is None
    with pytest.raises(TenantContextMissing):
        ЧТЕНИЕ_БЕЗ_КОНТЕКСТА[операция]()


def test_iso_c02_запись_без_контекста_организации_падает_громко(world):
    """Ни `save`, ни `bulk_create`, ни `append` не должны писать без организации."""
    now = world.a.org.created_at
    item = RequestListItem(
        aggregate_id=uuid.uuid4(), status="new", number=999, created_at=now, updated_at=now
    )
    with pytest.raises(TenantContextMissing):
        item.save()
    with pytest.raises(TenantContextMissing):
        RequestListItem.objects.bulk_create([item])
    with pytest.raises(TenantContextMissing):
        append(
            aggregate_type="dialog",
            aggregate_id=uuid.uuid4(),
            expected_version=0,
            events=[NewEvent("dialog.opened", {"client_id": "x"})],
        )


def test_iso_c03_system_scope_внутри_организации_отказывает(world):
    """Повышение доступа до всех тенантов из контекста организации запрещено."""
    with organization_scope(world.a.org.id):
        with pytest.raises(RuntimeError):
            with system_scope():
                RequestListItem.all_objects.count()
        # и после отказа контекст остался прежним
        assert get_current_organization_id() == str(world.a.org.id)
        assert {i.organization_id for i in RequestListItem.objects.all()} == {world.a.org.id}


def test_iso_c04_вложенный_вход_в_другую_организацию_отказывает(world):
    """`organization_scope(B)` внутри `organization_scope(A)` это то же повышение, что
    и `system_scope`: код слоя представления перешёл бы в чужого тенанта одной строкой.
    """
    with organization_scope(world.a.org.id):
        with pytest.raises(Exception):
            with organization_scope(world.b.org.id):
                ids = {i.organization_id for i in RequestListItem.objects.all()}
                pytest.fail(
                    "Вложенный вход в организацию B разрешён, выборка вернула строки "
                    f"организаций: {sorted(map(str, ids))}"
                )


def test_iso_c05_организация_внутри_system_scope_всё_равно_фильтрует(world):
    """Обратный порядок: `organization_scope(A)` внутри `system_scope()`. Контекст
    организации задан, поэтому выборка обязана быть отфильтрована по A. Сторожевая
    задача очереди идёт по всем организациям именно так."""
    with system_scope():
        with organization_scope(world.a.org.id):
            ids = {i.organization_id for i in RequestListItem.objects.all()}
    assert ids == {world.a.org.id}, (
        "В системном контексте вложенный organization_scope(A) не фильтрует: "
        f"получены организации {sorted(map(str, ids))}"
    )


def test_iso_c06_контекст_восстанавливается_после_исключения_и_выхода(world):
    assert get_current_organization_id() is None
    with pytest.raises(ZeroDivisionError):
        with organization_scope(world.a.org.id):
            _ = 1 / 0
    assert get_current_organization_id() is None
    with pytest.raises(TenantContextMissing):
        RequestListItem.objects.count()

    with pytest.raises(ZeroDivisionError):
        with system_scope():
            _ = 1 / 0
    with pytest.raises(TenantContextMissing):
        RequestListItem.objects.count()


def test_iso_c07_контекст_не_виден_в_другом_потоке(world):
    """Фоновый поток, порождённый внутри запроса, не наследует организацию тихо."""
    результат: dict[str, object] = {}

    def работа():
        результат["org"] = get_current_organization_id()
        try:
            RequestListItem.objects.count()
            результат["исключение"] = None
        except TenantContextMissing as exc:
            результат["исключение"] = exc
        finally:
            connection.close()

    with organization_scope(world.a.org.id):
        поток = threading.Thread(target=работа)
        поток.start()
        поток.join(timeout=10)

    assert результат["org"] is None
    assert isinstance(результат["исключение"], TenantContextMissing)


@pytest.mark.parametrize("значение", ["", "не-uuid", "0", " ", "null"])
def test_iso_c08_негодный_идентификатор_организации_не_отдаёт_данные(world, значение):
    """Пустая или мусорная организация даёт ошибку, а не «всё»."""
    with pytest.raises(Exception):
        with organization_scope(значение):
            rows = list(RequestListItem.objects.all())
            pytest.fail(f"Выборка с организацией {значение!r} вернула {len(rows)} строк")


def test_iso_c09_organization_scope_none_отказывает(world):
    with pytest.raises(ValueError):
        with organization_scope(None):
            pass


def test_iso_c10_набор_записей_не_перепривязывается_к_другой_организации(world):
    """Набор, созданный в контексте A, не «перепривязывается» к B при вычислении.

    Безопасных исходов здесь два, и проверяется именно свойство, а не устройство:

    * строки A — условие по организации попало в запрос при построении набора;
    * пусто — подключение к этому моменту говорит за B, и политика базы не
      отдаёт ей строки A.

    Второе и происходит после включения построчной защиты. Недопустим только
    третий исход: строки B. Он означал бы, что отложенное вычисление набора
    подменило организацию.
    """
    with organization_scope(world.a.org.id):
        набор = RequestListItem.objects.all()
    with organization_scope(world.b.org.id):
        organizations = {i.organization_id for i in набор}
    assert organizations <= {world.a.org.id}, (
        f"Набор, построенный в организации A, при вычислении в организации B вернул "
        f"строки организаций {sorted(map(str, organizations))}"
    )


def test_iso_c11_поток_не_удерживает_контекст_между_элементами():
    """`TenantContextMiddleware._scoped_stream` оборачивает потоковый ответ. Между
    двумя элементами потока генератор приостановлен, а организация остаётся
    выставленной у потребителя: пока сервер отдаёт поток, чужой код в том же потоке
    исполнения работает «внутри» организации потока."""

    def тело():
        yield b"1"
        yield b"2"

    поток = TenantContextMiddleware._scoped_stream(str(uuid.uuid4()), тело())
    next(поток)
    утекло = get_current_organization_id()
    try:
        assert утекло is None, (
            f"После выдачи первого элемента потока контекст организации {утекло} "
            "остался выставленным у потребителя"
        )
    finally:
        поток.close()


def test_iso_c12_два_потока_ответа_не_подменяют_друг_другу_организацию():
    """Два потоковых ответа разных организаций, читаемых вперемешку (асинхронный
    сервер так и делает), обязаны видеть каждый свою организацию."""
    org_a, org_b = str(uuid.uuid4()), str(uuid.uuid4())

    def тело():
        for _ in range(2):
            yield get_current_organization_id()

    поток_a = TenantContextMiddleware._scoped_stream(org_a, тело())
    поток_b = TenantContextMiddleware._scoped_stream(org_b, тело())
    try:
        увидели = [next(поток_a), next(поток_b), next(поток_a), next(поток_b)]
    finally:
        # закрываем в обратном порядке открытия, иначе сам тест оставит организацию
        # выставленной в потоке исполнения
        поток_b.close()
        поток_a.close()
    assert увидели == [org_a, org_b, org_a, org_b], f"Организации в потоках: {увидели}"
