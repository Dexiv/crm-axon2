"""Стенд тестов изоляции тенантов (R8-30-03).

Установка роли: пробить изоляцию, а не подтвердить её. Тесты написаны по контрактам
(`00_КОНТРАКТЫ.md`: АИ-10, К-10, К-11, К-12; ADR-0021), а не по реализации. Если тест
красный, это результат проверки; ослаблять его нельзя.

Что поднимает стенд:

* две организации, A и B;
* в каждой администратор, сотрудник и клиент (роль `client`);
* в каждой диалог, заявка, ещё несколько заявок для пагинации;
* в каждой диалог и заявка с ОДИНАКОВЫМИ идентификаторами агрегата: журнал допускает
  одинаковые идентификаторы у разных тенантов (уникальный индекс включает организацию),
  и именно такие пары ломают код, который где-то забыл про организацию;
* канарейки: в каждый текст организации вшита метка `AXON-CANARY-PII-<A|B>`. Метка
  чужой организации в любом ответе организации-наблюдателя это утечка.

Данные создаются через сами агрегаты (так же, как создаст продуктовый код), поэтому
проекции строятся штатной подпиской.
"""

from __future__ import annotations

import os
import uuid
from dataclasses import dataclass, field

import pytest
from django.conf import settings
from django.db import connection, connections
from django.test.utils import setup_databases, teardown_databases
from rest_framework.test import APIClient

from axon.core.dialog.aggregate import Dialog
from axon.core.request.aggregate import Request
from axon.core.tenancy import (
    _current_organization_id,
    _system_scope,
    organization_scope,
    system_scope,
)
from axon.clients.models import Client
from axon.organizations.models import Organization, User

# Одинаковые идентификаторы агрегатов в двух организациях.
SHARED_DIALOG_ID = uuid.UUID("11111111-1111-4111-8111-111111111111")
SHARED_REQUEST_ID = uuid.UUID("22222222-2222-4222-8222-222222222222")

# Сколько дополнительных заявок создаётся на организацию (для пагинации).
EXTRA_REQUESTS = 6


@dataclass
class Tenant:
    label: str
    org: Organization
    admin: User
    staff: User
    client: User
    canary: str
    client_card_id: uuid.UUID
    profile_version_id: uuid.UUID
    dialog_id: uuid.UUID
    request_id: uuid.UUID
    extra_request_ids: list[uuid.UUID] = field(default_factory=list)

    @property
    def request_ids(self) -> set[str]:
        return {str(self.request_id), str(SHARED_REQUEST_ID), *map(str, self.extra_request_ids)}

    @property
    def dialog_ids(self) -> set[str]:
        return {str(self.dialog_id), str(SHARED_DIALOG_ID)}

    @property
    def request_total(self) -> int:
        # собственная + общая + дополнительные
        return 2 + len(self.extra_request_ids)

    @property
    def dialog_total(self) -> int:
        return 2


@dataclass
class World:
    a: Tenant
    b: Tenant

    def other(self, tenant: Tenant) -> Tenant:
        return self.b if tenant is self.a else self.a


# ─────────────── роли базы: создаёт владелец, проверяется приложение ───────────────

OWNER_ROLE = (
    os.environ.get("POSTGRES_USER", "axon"),
    os.environ.get("POSTGRES_PASSWORD", "axon"),
)
APP_ROLE = (
    os.environ.get("AXON_DB_USER", "axon_app"),
    os.environ.get("AXON_DB_PASSWORD", "axon_app"),
)


# Какая роль выставлена сейчас. Нужна, чтобы не переподключаться к базе перед
# каждым из четырёх с лишним сотен тестов: переключение стоит закрытия
# подключений, а меняется роль в считаных тестах.
_текущая_роль: tuple[str, str] | None = None


def _use_role(role: tuple[str, str]) -> None:
    """Переключить подключение по умолчанию на указанную роль.

    Словарь настроек правится на месте: именно на этот объект ссылается уже
    созданная обёртка подключения, поэтому после закрытия подключение поднимется
    с новыми данными без пересборки настроек Django.
    """
    global _текущая_роль
    if _текущая_роль == role:
        return
    user, password = role
    for target in (settings.DATABASES["default"], connections.databases["default"]):
        target["USER"] = user
        target["PASSWORD"] = password
    connections.close_all()
    _текущая_роль = role


@pytest.fixture(scope="session")
def django_db_setup(django_db_blocker):
    """Тестовая база создаётся владельцем, а проверяется ролью приложения.

    Иначе часть проверок бессмысленна. `has_table_privilege` у владельца таблицы
    всегда истинно, поэтому запрет изменять журнал (К-11 п. 1) на владельце проверить
    нельзя в принципе. И политики построчной защиты: без `FORCE ROW LEVEL SECURITY`
    владелец им не подчиняется, а проверять надо ту роль, которой работает приложение.

    Поэтому: создание базы и миграции — под владельцем (ему нужно право создавать
    базу и таблицы), сами тесты — под ролью приложения. Роль и права ей выдаёт
    миграция `projections/0002`, она же выполняется в тестовой базе, так что
    отдельной подготовки стенда не требуется.

    Побочное следствие: эта замена отключает `--reuse-db` и прочие ключи
    pytest-django, относящиеся к созданию базы.
    """
    _use_role(OWNER_ROLE)
    with django_db_blocker.unblock():
        конфигурация = setup_databases(verbosity=0, interactive=False)

    _use_role(APP_ROLE)
    try:
        yield
    finally:
        # Удалять базу тоже владельцу: роль приложения этого права не имеет.
        _use_role(OWNER_ROLE)
        with django_db_blocker.unblock():
            teardown_databases(конфигурация, verbosity=0)


def _make_org(label: str) -> Organization:
    suffix = uuid.uuid4().hex[:8]
    return Organization.objects.create(
        name=f"Организация {label} {suffix}",
        slug=f"iso-{label.lower()}-{suffix}",
        widget_key=uuid.uuid4().hex,
    )


def _make_user(org: Organization, label: str, role: str) -> User:
    return User.objects.create_user(
        email=f"{role}.{label.lower()}.{uuid.uuid4().hex[:6]}@example.com",
        password=None,
        organization=org,
        role=role,
        full_name=f"{role} {label}",
    )


def _seed(label: str) -> Tenant:
    org = _make_org(label)
    admin = _make_user(org, label, "admin")
    staff = _make_user(org, label, "staff")
    client = _make_user(org, label, "client")
    canary = f"AXON-CANARY-PII-{label}"
    # Настоящая карточка клиента, а не случайный идентификатор: ссылку на
    # клиента агрегат диалога теперь сверяет с организацией (ISO-06, Р-24).
    with organization_scope(org.id):
        карточка = Client.objects.create(full_name=f"Клиент {label} {canary}")
    client_card_id = карточка.id
    profile = uuid.uuid4()

    with organization_scope(org.id):
        dialog = Dialog.new()
        dialog.open(client_id=client_card_id, profile_version_id=profile, channel="web")
        dialog.receive_message(text=f"{canary} собственный диалог")
        dialog.commit()

        shared_dialog = Dialog.new(SHARED_DIALOG_ID)
        shared_dialog.open(client_id=client_card_id, profile_version_id=profile, channel="web")
        shared_dialog.receive_message(text=f"{canary} общий идентификатор диалога")
        shared_dialog.commit()

        request = Request.new()
        request.create(
            dialog_id=dialog.id,
            profile_version_id=profile,
            fields={"note": f"{canary} собственная заявка"},
        )
        request.assign(user_id=str(staff.id))
        request.commit()

        shared_request = Request.new(SHARED_REQUEST_ID)
        shared_request.create(
            dialog_id=shared_dialog.id,
            profile_version_id=profile,
            fields={"note": f"{canary} общий идентификатор заявки"},
        )
        shared_request.commit()

        extra_ids = []
        for index in range(EXTRA_REQUESTS):
            extra = Request.new()
            extra.create(
                dialog_id=dialog.id,
                profile_version_id=profile,
                fields={"note": f"{canary} заявка для пагинации {index}"},
            )
            extra.commit()
            extra_ids.append(extra.id)

    return Tenant(
        label=label,
        org=org,
        admin=admin,
        staff=staff,
        client=client,
        canary=canary,
        client_card_id=client_card_id,
        profile_version_id=profile,
        dialog_id=dialog.id,
        request_id=request.id,
        extra_request_ids=extra_ids,
    )


@pytest.fixture(autouse=True)
def _только_тестовая_база(db):
    """Страховка: набор никогда не должен работать с боевой базой `axon`."""
    name = connection.settings_dict["NAME"]
    assert name.startswith("test_"), f"Тесты запущены не на тестовой базе: {name}"


@pytest.fixture(autouse=True)
def _чистый_контекст():
    """Контекст организации не должен переживать тест: утечка из одного теста
    превратила бы соседний в ложно зелёный или ложно красный."""
    yield
    _current_organization_id.set(None)
    _system_scope.set(False)


@pytest.fixture(autouse=True)
def _роль_приложения():
    """Каждый тест начинается под ролью приложения.

    Возврат роли сделан в начале следующего теста, а не в конце текущего, и это
    не прихоть. pytest-django очищает базу между тестами с настоящими
    транзакциями командой `flush`, а она идёт в ЗАВЕРШЕНИИ теста — позже, чем
    завершилась бы фикстура, вернувшая роль. Очистка выполняется `TRUNCATE`, и
    под ролью приложения она невозможна: этого права у неё нет по К-11 п. 1.
    """
    _use_role(APP_ROLE)


@pytest.fixture
def владельцем_базы():
    """Выполнить тест под ролью владельца базы.

    Нужна тестам с настоящими транзакциями: см. пояснение выше. Роль обратно не
    возвращается — это делает `_роль_приложения` в начале следующего теста.
    """
    _use_role(OWNER_ROLE)
    yield


@pytest.fixture
def world(db) -> World:
    return World(a=_seed("A"), b=_seed("B"))


@pytest.fixture
def make_client():
    """Фабрика клиентов API. Вход через сессию, как в браузере."""

    def factory(user: User | None = None) -> APIClient:
        client = APIClient()
        if user is not None:
            client.force_login(user)
        return client

    return factory


def body_text(response) -> str:
    return response.content.decode("utf-8", errors="replace")


def error_of(response) -> dict:
    """Тело ошибки по К-10; падает с понятным сообщением, если тело не JSON."""
    try:
        return response.json()["error"]
    except Exception as exc:  # noqa: BLE001
        raise AssertionError(
            f"Тело ответа {response.status_code} не в формате К-10: {body_text(response)[:200]!r}"
        ) from exc


def rows_in_db(model, **filters) -> list:
    """Содержимое таблицы поверх всех организаций, мимо проверяемого фильтра.

    Нужно только для сверки «что на самом деле лежит в базе». Вызывать вне
    `organization_scope`: `system_scope` внутри организации запрещён.
    """
    with system_scope():
        return list(model.all_objects.filter(**filters).order_by("pk"))
