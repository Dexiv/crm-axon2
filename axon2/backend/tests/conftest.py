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
from django.utils import timezone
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
from axon.core.profile.canonical import checksum
from axon.core.profile.schema_builder import SCHEMA_VERSION
from axon.organizations.models import Organization, User
from axon.profiles.models import ProfileVersion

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



@pytest.fixture(autouse=True, scope="session")
def _брокер_в_памяти():
    """Прогон тестов не ходит к брокеру задач.

    Ход ассистента ставится в очередь через `on_commit`, и в тестах с
    настоящими транзакциями этот обработчик срабатывает по-настоящему: Celery
    идёт к Redis. На машине разработчика Redis поднят стендом, и прогон зелёный;
    в сборке его нет, и четыре проверки падали с «Connection refused»
    (журнал Р-53).

    Причина та же, что у подмены поставщика модели: **тест, зависящий от
    внешней службы, проверяет не код, а окружение**. Зелёный у себя и красный в
    сборке — худший вид такой зависимости: её ищут в коде, которого она не
    касается.

    Брокер в памяти, а не «выполнять задачи сразу» (`task_always_eager`):
    второе исполняло бы ход прямо в момент постановки, и проверки «ход стоит в
    очереди и ещё не выполнен» потеряли бы смысл. Здесь же постановка проходит
    ровно так, как в работе, а задача просто никуда не уходит.
    """
    from celery import current_app

    прежний = current_app.conf.broker_url
    current_app.conf.broker_url = "memory://"
    yield
    current_app.conf.broker_url = прежний


@pytest.fixture(autouse=True)
def _поставщик_модели_заглушка(settings, request):
    """Прогон тестов не ходит к живой модели и не тратит деньги.

    Настройки берутся из окружения, а окружение стенда называет живого
    поставщика — и тогда обычный прогон тестов начинает обращаться к внешнему
    API. Обнаружено так: набор упал с «превышен суточный лимит бесплатных
    моделей», то есть лимит, нужный живым прогонам, израсходовали тесты
    (журнал Р-47).

    Три причины, по которым это не мелочь: прогон начинает стоить денег; он
    перестаёт быть воспроизводимым — чужой отказ по частоте выглядит как
    падение; и он становится небезопасным для зачётных прогонов, потому что
    съедает их квоту.

    Тест, которому нужен именно живой поставщик, помечается `live_model` — и
    тогда фикстура отходит в сторону. Таких тестов в наборе нет: живые прогоны
    запускаются отдельной командой, а не из набора.
    """
    if request.node.get_closest_marker("live_model"):
        return
    settings.AXON_LLM_PROVIDER = "fake"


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


@dataclass
class ПустойТенант:
    """Организация с учётными записями и без единой строки данных."""

    org: Organization
    admin: User
    staff: User
    client: User


@dataclass
class ПустойМир:
    a: ПустойТенант
    b: ПустойТенант


@pytest.fixture
def пустые_организации(db) -> "ПустойМир":
    """Две организации без диалогов, заявок и версий профиля.

    Нужна тем наборам, которые проверяют не изоляцию, а сам движок: счётчик
    версий профиля, классы запрета публикации, откат. Стенд `world` для них не
    подходит с тех пор, как он публикует организациям по версии профиля (без неё
    ссылку диалога не на что сверять, журнал Р-24). Общий стенд заставил бы их
    считать версии от единицы вместо нуля, и каждая правка стенда красила бы
    проверки публикации — то есть показывала бы не то, что сломалось.
    """
    return ПустойМир(a=_пустой("A"), b=_пустой("B"))


def _пустой(label: str) -> ПустойТенант:
    org = _make_org(label)
    return ПустойТенант(
        org=org,
        admin=_make_user(org, label, "admin"),
        staff=_make_user(org, label, "staff"),
        client=_make_user(org, label, "client"),
    )


def _опубликованная_версия(label: str) -> uuid.UUID:
    """Версия профиля организации стенда.

    Создаётся моделью напрямую, а не публикацией через `profiles.services`, и
    это осознанно. Стенд проверяет изоляцию тенантов, а публикация тянет за
    собой пять классов запрета и реестр адаптеров: привяжи стенд к ним — и
    четыре сотни проверок изоляции начнут краснеть от правки в проверках
    публикации, то есть покажут не то, что сломалось.

    Документ при этом настоящий, а не пустой: по нему видно, на что ссылается
    диалог, и его можно прочитать снимком профиля, если понадобится.
    """
    payload = {
        "schema_version": SCHEMA_VERSION,
        "meta": {
            "name": f"Организация {label}",
            "locale": "ru-RU",
            "currency": "KGS",
            "timezone": "Asia/Bishkek",
            "money_scale": 2,
        },
        "company": {"legal_name": f"ОсОО «{label}»"},
        "services": [{"code": "base", "title": "Услуга", "unit": "item"}],
        "fields": [],
        "scenario": {"initial_stage": "greet", "stages": [], "transitions": []},
        "operations": [],
        "adapter": {"name": "hotel", "version": "1.0"},
    }
    версия = ProfileVersion.objects.create(
        number=1,
        schema_version=SCHEMA_VERSION,
        payload=payload,
        checksum=checksum(payload),
        status=ProfileVersion.Status.PUBLISHED,
        published_at=timezone.now(),
        note="стенд тестов изоляции",
    )
    return версия.id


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
    # Настоящая карточка клиента и настоящая версия профиля, а не случайные
    # идентификаторы: обе ссылки агрегаты теперь сверяют с организацией
    # (ISO-06, Р-24 закрыт).
    with organization_scope(org.id):
        карточка = Client.objects.create(full_name=f"Клиент {label} {canary}")
        profile = _опубликованная_версия(label)
    client_card_id = карточка.id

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
