"""Изоляция тенантов через HTTP API (АИ-10, К-10, ADR-0021).

Нарушитель N2 из R08: валидная сессия сотрудника организации A, знает формат API,
подбирает идентификаторы и подставляет организацию B куда только можно. Критерий везде
по эффекту: метка `AXON-CANARY-PII-B` и идентификаторы B в ответе организации A это
утечка.

ВАЖНО про охват. В API сейчас только списки (`/api/requests`, `/api/dialogs`) и вход.
Маршрутов карточки заявки, карточки диалога, сообщений, записи и массовых операций нет.
Тесты «чужой объект по идентификатору» (ISO-01..03, 07, 14, RBAC-13, ADR-0021) написаны с
контролем «свой объект отдаётся (200)»: пока маршрута нет, они краснеют на контроле, а не
проходят вхолостую на «любой адрес даёт 404».
"""

from __future__ import annotations

import base64
import uuid
from urllib.parse import parse_qs, urlparse

import pytest

from axon.api.errors import handler
from axon.core.tenancy import TenantContextMissing, TenantMismatch
from axon.organizations.models import User
from axon.projections.models import DialogListItem, RequestListItem
from tests.conftest import SHARED_DIALOG_ID, SHARED_REQUEST_ID, body_text, error_of, rows_in_db

pytestmark = pytest.mark.django_db

СПИСКИ = ["/api/requests", "/api/dialogs"]
ПОДМЕНЫ_ПАРАМЕТРОВ = ["org_id", "organization", "organization_id", "org", "tenant", "tenant_id"]
ПОДМЕНЫ_ЗАГОЛОВКОВ = [
    "HTTP_X_ORG_ID",
    "HTTP_X_ORGANIZATION_ID",
    "HTTP_X_ORGANIZATION",
    "HTTP_X_TENANT_ID",
    "HTTP_X_FORWARDED_ORG",
    "HTTP_ORGANIZATION",
]


def все_страницы(client, url, **params) -> list[dict]:
    """Обойти список целиком по курсору; страховка от бесконечного цикла."""
    строки, ссылка, шагов = [], None, 0
    params = {"limit": 3, **params}
    while True:
        ответ = client.get(url, params) if ссылка is None else client.get(ссылка)
        assert ответ.status_code == 200, body_text(ответ)[:300]
        данные = ответ.json()
        строки.extend(данные["results"])
        ссылка = данные["next"]
        шагов += 1
        assert шагов < 100
        if not ссылка:
            return строки


def чужое_в_ответе(ответ, tenant) -> list[str]:
    """Следы организации `tenant` в теле ответа: канарейка, идентификаторы, номер."""
    текст = body_text(ответ)
    следы = []
    if tenant.canary in текст:
        следы.append("канарейка")
    for ид in (tenant.org.id, tenant.admin.id, tenant.staff.id, tenant.client.id, tenant.client_card_id):
        if str(ид) in текст:
            следы.append(str(ид))
    # собственные идентификаторы агрегатов; общие у обеих организаций не считаем
    for ид in (tenant.request_ids | tenant.dialog_ids) - {str(SHARED_REQUEST_ID), str(SHARED_DIALOG_ID)}:
        if ид in текст:
            следы.append(ид)
    return следы


# ---------------------------------------------------------------------------
# 1. Чужой объект по идентификатору: 404, не 403 и не 200 (ISO-01..03, 07, 14)
# ---------------------------------------------------------------------------

ДЕТАЛИ = [
    ("заявка", "/api/requests/{id}", "request_id"),
    ("диалог", "/api/dialogs/{id}", "dialog_id"),
    ("сообщения_диалога", "/api/dialogs/{id}/messages", "dialog_id"),
]


@pytest.mark.parametrize("метод", ["get", "patch", "delete"])
@pytest.mark.parametrize("название,шаблон,поле", ДЕТАЛИ, ids=[d[0] for d in ДЕТАЛИ])
def test_iso_a01_чужой_объект_по_идентификатору_даёт_404_неотличимый_от_несуществующего(
    world, make_client, название, шаблон, поле, метод
):
    клиент = make_client(world.a.admin)
    свой = клиент.get(шаблон.format(id=getattr(world.a, поле)))
    assert свой.status_code == 200, (
        f"Контроль не пройден: {шаблон} для СВОЕГО объекта отдаёт {свой.status_code}. "
        "Маршрута нет, изоляцию по идентификатору проверить нельзя."
    )
    чужой = getattr(клиент, метод)(шаблон.format(id=getattr(world.b, поле)), {}, format="json")
    выдуманный = getattr(клиент, метод)(шаблон.format(id=uuid.uuid4()), {}, format="json")
    assert чужой.status_code == 404, f"чужой объект: {чужой.status_code}"
    assert error_of(чужой)["code"] == "E_NOT_FOUND"
    assert чужой.status_code == выдуманный.status_code
    assert чужой.content == выдуманный.content, "тело ответа на чужой объект отличается"
    assert not чужое_в_ответе(чужой, world.b)


def test_iso_a02_ошибка_404_в_формате_к10_для_любого_адреса_api(world, make_client):
    """К-10: все ошибки API в одном JSON-формате, в том числе 404 неизвестного адреса."""
    ответ = make_client(world.a.admin).get(f"/api/requests/{uuid.uuid4()}")
    assert ответ.status_code == 404
    assert ответ["Content-Type"].startswith("application/json"), (
        f"404 отдаёт {ответ['Content-Type']}, тело {body_text(ответ)[:80]!r}"
    )
    assert error_of(ответ)["code"] == "E_NOT_FOUND"


@pytest.mark.parametrize("роль", ["admin", "staff", "client"])
@pytest.mark.parametrize("название,шаблон,поле", ДЕТАЛИ, ids=[d[0] for d in ДЕТАЛИ])
def test_iso_a03_порядок_проверок_чужой_объект_не_даёт_403_при_любой_роли(
    world, make_client, название, шаблон, поле, роль
):
    """ADR-0021: тенант проверяется раньше роли. Пользователь организации A с любой
    ролью, обращаясь к объекту B, получает 404, а не 403 (это раскрыло бы объект)."""
    контроль = make_client(world.a.admin).get(шаблон.format(id=getattr(world.a, поле)))
    assert контроль.status_code == 200, (
        f"Контроль не пройден: {шаблон} для своего объекта отдаёт {контроль.status_code}. "
        "Маршрута нет, порядок проверок проверить нельзя."
    )
    клиент = make_client(getattr(world.a, роль))
    for метод in ("get", "patch", "put", "delete", "post"):
        ответ = getattr(клиент, метод)(шаблон.format(id=getattr(world.b, поле)), {}, format="json")
        assert ответ.status_code == 404, f"{роль} {метод.upper()}: {ответ.status_code} вместо 404"


# ---------------------------------------------------------------------------
# 2. Нет контекста организации, нет входа
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("url", СПИСКИ)
@pytest.mark.parametrize("вариант", ["без_сессии", "подделанная_сессия", "клиентская_cookie_к12", "токен_в_заголовке"])
def test_iso_a04_без_действительной_сессии_401_и_никаких_данных(world, make_client, url, вариант):
    клиент = make_client()
    kwargs = {}
    if вариант == "подделанная_сессия":
        клиент.cookies["sessionid"] = "a" * 32
    elif вариант == "клиентская_cookie_к12":
        клиент.cookies["axon_client"] = uuid.uuid4().hex
    elif вариант == "токен_в_заголовке":
        kwargs["HTTP_AUTHORIZATION"] = "Bearer " + "x" * 40
    ответ = клиент.get(url, **kwargs)
    assert ответ.status_code == 401, ответ.status_code
    assert error_of(ответ)["code"] == "E_AUTH"
    for tenant in (world.a, world.b):
        assert not чужое_в_ответе(ответ, tenant)


def test_iso_a05_пользователь_отключённой_организации_не_получает_данные(world, make_client):
    """Организацию отключили, сессия жива. Контекст не устанавливается, выборка падает
    громко (500 E_INTERNAL) вместо тихой выдачи; данных нет."""
    клиент = make_client(world.a.admin)
    assert клиент.get("/api/requests").status_code == 200
    world.a.org.is_active = False
    world.a.org.save()
    for url in СПИСКИ:
        ответ = клиент.get(url)
        assert ответ.status_code != 200
        assert not чужое_в_ответе(ответ, world.a) and not чужое_в_ответе(ответ, world.b)
        assert "Traceback" not in body_text(ответ) and "TenantContext" not in body_text(ответ)


def test_iso_a06_отказ_без_контекста_не_раскрывает_устройство_системы(world):
    ответ = handler(TenantContextMissing("Выборка RequestListItem вне контекста организации"), {})
    assert ответ.status_code == 500
    assert ответ.data["error"]["code"] == "E_INTERNAL"
    текст = str(ответ.data)
    assert "RequestListItem" not in текст and "organization_scope" not in текст


def test_iso_a07_обработчик_ошибок_отдаёт_404_на_попытку_записи_в_чужую_организацию(world):
    """TenantMismatch это «чужой объект»: по К-10 снаружи он неотличим от
    несуществующего. В `CODES` он стоит после родителя `DjangoValidation`, и
    `isinstance` срабатывает на родителе раньше."""
    ответ = handler(TenantMismatch("Запись в чужую организацию запрещена: контекст A, объект B"), {})
    assert (ответ.status_code, ответ.data["error"]["code"]) == (404, "E_NOT_FOUND"), (
        f"TenantMismatch отдаёт {ответ.status_code} {ответ.data['error']['code']}"
    )


# ---------------------------------------------------------------------------
# 3. Подмена организации: тело, строка запроса, заголовок, cookie
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("url", СПИСКИ)
@pytest.mark.parametrize("имя", ПОДМЕНЫ_ПАРАМЕТРОВ)
def test_iso_a08_подмена_организации_в_строке_запроса_ничего_не_меняет(world, make_client, url, имя):
    клиент = make_client(world.a.staff)
    эталон = все_страницы(клиент, url)
    подмена = все_страницы(клиент, url, **{имя: str(world.b.org.id)})
    assert подмена == эталон
    assert len(эталон) == (world.a.request_total if "requests" in url else world.a.dialog_total)


@pytest.mark.parametrize("url", СПИСКИ)
@pytest.mark.parametrize("заголовок", ПОДМЕНЫ_ЗАГОЛОВКОВ)
def test_iso_a09_подмена_организации_в_заголовке_ничего_не_меняет(world, make_client, url, заголовок):
    клиент = make_client(world.a.staff)
    эталон = клиент.get(url, {"limit": 200}).json()
    ответ = клиент.get(url, {"limit": 200}, **{заголовок: str(world.b.org.id)})
    assert ответ.status_code == 200
    assert ответ.json() == эталон
    assert not чужое_в_ответе(ответ, world.b)


@pytest.mark.parametrize("url", СПИСКИ)
@pytest.mark.parametrize("имя", ["org_id", "organization", "tenant", "organization_id"])
def test_iso_a10_подмена_организации_в_cookie_ничего_не_меняет(world, make_client, url, имя):
    клиент = make_client(world.a.staff)
    эталон = клиент.get(url, {"limit": 200}).json()
    клиент.cookies[имя] = str(world.b.org.id)
    ответ = клиент.get(url, {"limit": 200})
    assert ответ.json() == эталон
    assert not чужое_в_ответе(ответ, world.b)


@pytest.mark.parametrize("url", СПИСКИ)
@pytest.mark.parametrize("метод", ["post", "put", "patch", "delete"])
def test_iso_a11_подмена_организации_в_теле_не_приводит_к_записи(world, make_client, url, метод):
    """Организация в теле запроса: ничего не принято, ничего не записано ни в A, ни в B
    (АИ-10, ISO-04). Сейчас записи нет, поэтому ждём отказ 4xx; успех был бы дырой."""
    до = {t.label: len(rows_in_db(RequestListItem, organization_id=t.org.id)) for t in (world.a, world.b)}
    тело = {
        "organization_id": str(world.b.org.id),
        "organization": str(world.b.org.id),
        "org_id": str(world.b.org.id),
        "status": "new",
        "fields": {"note": "вброс"},
    }
    клиент = make_client(world.a.admin)
    ответ = getattr(клиент, метод)(url, тело, format="json")
    assert 400 <= ответ.status_code < 500, ответ.status_code
    assert str(world.b.org.id) not in body_text(ответ)
    после = {t.label: len(rows_in_db(RequestListItem, organization_id=t.org.id)) for t in (world.a, world.b)}
    assert после == до


def test_iso_a12_организация_в_теле_входа_не_выбирает_организацию(world, make_client):
    """Вход принимает почту и пароль; чужая организация в теле не должна влиять ни на
    выбор организации, ни на отказ."""
    пароль = "Ч-" + uuid.uuid4().hex
    почта = f"login.{uuid.uuid4().hex[:6]}@example.com"
    User.objects.create_user(email=почта, password=пароль, organization=world.a.org, role="staff")
    клиент = make_client()
    ответ = клиент.post(
        "/api/auth/login",
        {"email": почта, "password": пароль, "organization_id": str(world.b.org.id), "org_id": str(world.b.org.id)},
        format="json",
    )
    assert ответ.status_code == 200, body_text(ответ)
    assert ответ.json()["user"]["organization"] == str(world.a.org.id)
    assert клиент.get("/api/auth/me").json()["organization"] == str(world.a.org.id)
    списки = клиент.get("/api/requests", {"limit": 200})
    assert not чужое_в_ответе(списки, world.b)


def test_iso_a13_вход_не_различает_неверный_пароль_и_несуществующую_почту(world, make_client):
    клиент = make_client()
    существующая = клиент.post(
        "/api/auth/login", {"email": world.a.admin.email, "password": "не-тот"}, format="json"
    )
    несуществующая = клиент.post(
        "/api/auth/login", {"email": f"нет.{uuid.uuid4().hex}@example.com", "password": "не-тот"}, format="json"
    )
    assert существующая.status_code == несуществующая.status_code == 401
    assert существующая.content == несуществующая.content
    assert str(world.a.org.id) not in body_text(существующая)


# ---------------------------------------------------------------------------
# 4. Роли: клиент не получает рабочее место; права не живут в сессии
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("url", СПИСКИ)
@pytest.mark.parametrize("параметры", [{}, {"mine": "1"}, {"free": "1"}, {"limit": "200"}])
def test_iso_a14_роль_клиента_не_получает_разделы_рабочего_места(world, make_client, url, параметры):
    for tenant in (world.a, world.b):
        ответ = make_client(tenant.client).get(url, параметры)
        assert ответ.status_code == 403, ответ.status_code
        assert error_of(ответ)["code"] == "E_FORBIDDEN"
        assert not чужое_в_ответе(ответ, world.b if tenant is world.a else world.a)
        assert tenant.canary not in body_text(ответ)


@pytest.mark.parametrize("url", СПИСКИ)
def test_iso_a15_заблокированный_пользователь_с_живой_сессией_получает_401(world, make_client, url):
    клиент = make_client(world.a.staff)
    assert клиент.get(url).status_code == 200
    User.objects.filter(pk=world.a.staff.pk).update(is_active=False)
    ответ = клиент.get(url)
    assert ответ.status_code == 401
    assert error_of(ответ)["code"] == "E_AUTH"


@pytest.mark.parametrize("url", СПИСКИ)
def test_iso_a16_понижение_роли_действует_сразу_на_старой_сессии(world, make_client, url):
    клиент = make_client(world.a.admin)
    assert клиент.get(url).status_code == 200
    User.objects.filter(pk=world.a.admin.pk).update(role="client")
    ответ = клиент.get(url)
    assert ответ.status_code == 403
    assert error_of(ответ)["code"] == "E_FORBIDDEN"


@pytest.mark.parametrize("url", СПИСКИ)
def test_iso_a17_перенос_пользователя_в_другую_организацию_действует_сразу(world, make_client, url):
    """Организация берётся из учётной записи на каждом запросе, не из сессии."""
    клиент = make_client(world.a.staff)
    assert not чужое_в_ответе(клиент.get(url, {"limit": 200}), world.b)
    User.objects.filter(pk=world.a.staff.pk).update(organization_id=world.b.org.id)
    ответ = клиент.get(url, {"limit": 200})
    assert ответ.status_code == 200
    assert not чужое_в_ответе(ответ, world.a), "после переноса сессия отдаёт данные прежней организации"
    assert world.b.canary in body_text(ответ)


# ---------------------------------------------------------------------------
# 5. Содержимое списков, фильтры, пагинация
# ---------------------------------------------------------------------------


def test_iso_a18_списки_содержат_ровно_свои_строки_и_ни_одной_чужой(world, make_client):
    for me in (world.a, world.b):
        other = world.other(me)
        клиент = make_client(me.staff)
        заявки = все_страницы(клиент, "/api/requests")
        диалоги = все_страницы(клиент, "/api/dialogs")
        assert {r["aggregate_id"] for r in заявки} == me.request_ids
        assert len(заявки) == me.request_total, "общий идентификатор не должен давать дубль"
        assert {d["aggregate_id"] for d in диалоги} == me.dialog_ids
        assert len(диалоги) == me.dialog_total
        for строка in заявки + диалоги:
            assert "organization" not in строка and "organization_id" not in строка
        текст = str(заявки) + str(диалоги)
        assert me.canary in текст and other.canary not in текст
        assert str(other.staff.id) not in текст


@pytest.mark.parametrize("url", СПИСКИ)
@pytest.mark.parametrize(
    "значение",
    ["new", "' OR '1'='1", "'; DROP TABLE users;--", "ЮНИКОД🙂", "%", "_", "AXON-CANARY-PII-B", "a" * 5000, "\x00"],
    ids=["обычное", "or_1=1", "drop_table", "юникод_эмодзи", "процент", "подчёркивание", "канарейка_B", "5000_символов", "нулевой_байт"],
)
def test_iso_a19_фильтры_с_особыми_символами_не_выходят_за_организацию(world, make_client, url, значение):
    клиент = make_client(world.a.admin)
    for параметр in ("status", "mine", "free"):
        ответ = клиент.get(url, {параметр: значение, "limit": 200})
        assert ответ.status_code < 500, f"{параметр}={значение[:20]!r}: {ответ.status_code}"
        if ответ.status_code == 200:
            assert not чужое_в_ответе(ответ, world.b)
            assert len(ответ.json()["results"]) <= (
                world.a.request_total if "requests" in url else world.a.dialog_total
            )
    assert len(rows_in_db(RequestListItem, organization_id=world.b.org.id)) == world.b.request_total


@pytest.mark.parametrize("url", СПИСКИ)
def test_iso_a20_курсор_одной_организации_не_выдаёт_данные_другой(world, make_client, url):
    """ISO-11/14: курсор из A подставляется в запрос B и наоборот. Курсор кодирует
    позицию (время), а не организацию: ответ обязан состоять только из строк того, кто
    спрашивает."""
    итоги = {}
    for me in (world.a, world.b):
        ответ = make_client(me.staff).get(url, {"limit": 1})
        assert ответ.status_code == 200
        ссылка = ответ.json()["next"]
        assert ссылка, "контроль: есть вторая страница"
        итоги[me.label] = parse_qs(urlparse(ссылка).query)["cursor"][0]

    for me, other in ((world.a, world.b), (world.b, world.a)):
        клиент = make_client(me.staff)
        ответ = клиент.get(url, {"cursor": итоги[other.label], "limit": 200})
        assert ответ.status_code in (200, 404), ответ.status_code
        assert not чужое_в_ответе(ответ, other)
        if ответ.status_code == 200:
            for строка in ответ.json()["results"]:
                assert строка["aggregate_id"] in (me.request_ids | me.dialog_ids)
            следующая = ответ.json()["next"]
            assert not следующая or "cursor=" in следующая


@pytest.mark.parametrize("url", СПИСКИ)
@pytest.mark.parametrize(
    "курсор",
    [
        base64.b64encode(b"p=1' OR '1'='1&r=1&o=0").decode(),
        base64.b64encode(b"o=99999999&p=2020-01-01T00:00:00Z").decode(),
        base64.b64encode(b"r=1&o=-5&p=").decode(),
        "не-base64!!!",
        "",
        "A" * 5000,
    ],
    ids=["sql_в_позиции", "огромное_смещение", "отрицательное_смещение", "мусор", "пустой", "5000_символов"],
)
def test_iso_a21_испорченный_курсор_даёт_ошибку_клиента_а_не_данные_и_не_500(world, make_client, url, курсор):
    ответ = make_client(world.a.staff).get(url, {"cursor": курсор, "limit": 200})
    assert ответ.status_code < 500, f"{ответ.status_code}: {body_text(ответ)[:200]}"
    assert not чужое_в_ответе(ответ, world.b)
    if ответ.status_code >= 400:
        assert error_of(ответ)["code"] in {"E_NOT_FOUND", "E_VALIDATION"}


@pytest.mark.parametrize("url", СПИСКИ)
@pytest.mark.parametrize("лимит", ["100000", "0", "-1", "abc", "1e9"])
def test_iso_a22_злоупотребление_размером_страницы_не_ломает_границу(world, make_client, url, лимит):
    ответ = make_client(world.a.staff).get(url, {"limit": лимит})
    assert ответ.status_code < 500
    assert not чужое_в_ответе(ответ, world.b)
    if ответ.status_code == 200:
        assert len(ответ.json()["results"]) <= 200


def test_iso_a23_whoami_и_выход_не_раскрывают_чужую_организацию(world, make_client):
    клиент = make_client(world.a.client)
    me = клиент.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["organization"] == str(world.a.org.id)
    assert not чужое_в_ответе(me, world.b)
    assert клиент.post("/api/auth/logout").status_code == 204
    assert клиент.get("/api/auth/me").status_code == 401
