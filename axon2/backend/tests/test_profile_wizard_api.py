"""API мастера настройки: черновик, предпросмотр, публикация, откат, песочница.

Экраны S7–S12 строятся поверх этих маршрутов, и проверяется здесь то, от чего
мастер зависит целиком: сохранение не требует полноты (иначе шаг три из шести
теряет введённое), отказ публикации называет **место**, а не только причину
(иначе подсветить нечего), а проверка черновика ничего не пишет.

Права — администратору. Сотрудник работает по настройке, а не настраивает:
право менять сценарий ассистента и список собираемых у клиента полей есть право
менять работу всей организации.
"""

from __future__ import annotations

import pytest

from axon.adapters.hotel import testkit as hk
from axon.adapters.registry import registry as adapters
from axon.core.tenancy import organization_scope
from axon.profiles import services
from axon.profiles.models import ProfileVersion, SandboxSnapshot
from tests.conftest import error_of

pytestmark = pytest.mark.django_db


МАРШРУТЫ_МАСТЕРА = (
    "/api/profile/schema",
    "/api/profile/draft",
    "/api/profile/versions",
)


@pytest.mark.parametrize("адрес", МАРШРУТЫ_МАСТЕРА)
@pytest.mark.parametrize("роль", ["staff", "client"])
def test_мастер_закрыт_всем_кроме_администратора(world, make_client, адрес, роль):
    ответ = make_client(getattr(world.a, роль)).get(адрес)
    assert ответ.status_code == 403, f"{адрес} для {роль}: {ответ.status_code}"


@pytest.mark.parametrize("адрес", МАРШРУТЫ_МАСТЕРА)
def test_мастер_без_сессии_закрыт(make_client, адрес):
    ответ = make_client().get(адрес)
    assert ответ.status_code == 401
    assert error_of(ответ)["code"] == "E_AUTH"


def test_схема_профиля_отдаётся_целиком(world, make_client):
    """Мастер строит формы по схеме сервера, а не по своей копии (ADR-0019).

    Вторая копия на фронтенде означала бы, что правила расходятся молча: сервер
    отвергает то, что форма приняла, и человек видит отказ там, где всё заполнил
    верно.
    """
    ответ = make_client(world.a.admin).get("/api/profile/schema")

    assert ответ.status_code == 200
    схема = ответ.json()
    assert схема["properties"]["schema_version"]["const"] == "1.0"
    assert "fields" in схема["properties"]


def test_черновика_нет_это_не_ошибка(пустые_организации, make_client):
    """«Черновика ещё нет» — обычное начало работы. Ответь мы `404`, мастер
    показал бы страницу ошибки вместо первого шага."""
    ответ = make_client(пустые_организации.a.admin).get("/api/profile/draft")

    assert ответ.status_code == 200
    assert ответ.json() == {"draft": None}


def test_черновик_сохраняется_неполным(пустые_организации, make_client):
    """Мастер идёт по шагам: отказ сохранить на третьем шаге из шести означал
    бы потерю введённого (ТЗ 3.1.3)."""
    админ = make_client(пустые_организации.a.admin)

    ответ = админ.put(
        "/api/profile/draft",
        {"payload": {"meta": {"name": "Пока только название"}}},
        format="json",
    )

    assert ответ.status_code == 200, ответ.content[:200]
    assert ответ.json()["draft"]["revision"] == 1
    # И читается обратно тем же, чем записан.
    прочитанное = админ.get("/api/profile/draft").json()["draft"]
    assert прочитанное["payload"]["meta"]["name"] == "Пока только название"


def test_правка_вслепую_отвергается_конфликтом(пустые_организации, make_client):
    """Два открытых окна мастера правят один черновик. Без номера правки второе
    сохранение молча затёрло бы первое, и человек узнал бы об этом, не
    обнаружив своей работы."""
    админ = make_client(пустые_организации.a.admin)
    админ.put("/api/profile/draft", {"payload": {"meta": {}}}, format="json")

    ответ = админ.put("/api/profile/draft", {"payload": {"meta": {}}}, format="json")

    assert ответ.status_code == 409
    assert error_of(ответ)["code"] == "E_CONFLICT"


def test_правка_с_номером_принимается(пустые_организации, make_client):
    админ = make_client(пустые_организации.a.admin)
    первый = админ.put(
        "/api/profile/draft", {"payload": {"meta": {}}}, format="json"
    ).json()

    ответ = админ.put(
        "/api/profile/draft",
        {
            "payload": {"meta": {"name": "Правка"}},
            "expected_revision": первый["draft"]["revision"],
        },
        format="json",
    )

    assert ответ.status_code == 200
    assert ответ.json()["draft"]["revision"] == первый["draft"]["revision"] + 1


def test_предпросмотр_ничего_не_пишет(пустые_организации, make_client):
    """Проверка, оставляющая следы, перестаёт быть проверкой: её начинают
    бояться, а пугливый администратор настройку не проверяет вовсе."""
    админ = make_client(пустые_организации.a.admin)

    ответ = админ.post(
        "/api/profile/preview", {"payload": hk.profile()}, format="json"
    )

    assert ответ.status_code == 200, ответ.content[:300]
    with organization_scope(str(пустые_организации.a.org.id)):
        assert ProfileVersion.objects.count() == 0
        assert services.current_draft() is None


def test_предпросмотр_показывает_этапы_и_недостижимое(пустые_организации, make_client):
    """Недостижимый этап публикацию не запрещает, но почти всегда означает
    ошибку настройки: поля, привязанные к нему, никто никогда не заполнит."""
    профиль = hk.profile()
    профиль["scenario"]["stages"].append(
        {"code": "nowhere", "title": "Тупик", "operations": []}
    )

    ответ = make_client(пустые_организации.a.admin).post(
        "/api/profile/preview", {"payload": профиль}, format="json"
    )

    сводка = ответ.json()["preview"]
    assert "nowhere" in сводка["unreachable_stages"]
    этапы = {э["code"]: э for э in сводка["stages"]}
    assert этапы["collect"]["reachable"] is True
    assert этапы["nowhere"]["reachable"] is False
    assert сводка["field_count"] == len(профиль["fields"])


def test_публикация_непубликуемого_называет_места(пустые_организации, make_client):
    """Критерий 60.2: мастер обязан подсветить поле и перевести на него фокус.

    Для этого ему нужен путь к каждому месту, а не одно сообщение, — поэтому
    код отдельный, а не общая ошибка проверки.
    """
    админ = make_client(пустые_организации.a.admin)
    негодный = hk.profile()
    негодный["scenario"]["transitions"] = [
        {"from": "collect", "to": "confirm", "when": {"field_filled": "нет_такого"}}
    ]
    админ.put("/api/profile/draft", {"payload": негодный}, format="json")

    ответ = админ.post("/api/profile/publish", {}, format="json")

    assert ответ.status_code == 409, ответ.content[:200]
    ошибка = error_of(ответ)
    assert ошибка["code"] == "E_PROFILE_NOT_PUBLISHABLE"
    места = ошибка["details"]["violations"]
    assert места and all(м["path"] for м in места)
    assert {м["class"] for м in места} <= {"P1", "P2", "P3", "P4", "P5"}


def test_публикация_годного_создаёт_версию(пустые_организации, make_client):
    админ = make_client(пустые_организации.a.admin)
    with organization_scope(str(пустые_организации.a.org.id)):
        hk.seed()
    админ.put("/api/profile/draft", {"payload": hk.profile()}, format="json")

    ответ = админ.post(
        "/api/profile/publish", {"note": "первая настройка"}, format="json"
    )

    assert ответ.status_code == 201, ответ.content[:300]
    версия = ответ.json()
    assert версия["number"] == 1
    assert версия["note"] == "первая настройка"
    история = админ.get("/api/profile/versions").json()["items"]
    assert [в["number"] for в in история] == [1]


def test_откат_создаёт_новую_версию_с_прежним_содержанием(
    пустые_организации, make_client
):
    """К-2 п. 3: история не переписывается. Равенство контрольных сумм —
    штатный признак того, что откат прошёл правильно."""
    админ = make_client(пустые_организации.a.admin)
    with organization_scope(str(пустые_организации.a.org.id)):
        первая = services.publish(hk.profile(), catalog=adapters)
        второй = hk.profile()
        второй["meta"]["name"] = "Другое название"
        services.publish(второй, catalog=adapters)

    ответ = админ.post("/api/profile/rollback", {"number": 1}, format="json")

    assert ответ.status_code == 201, ответ.content[:200]
    новая = ответ.json()
    assert новая["number"] == 3
    assert новая["checksum"] == первая.checksum


def test_откат_к_несуществующей_версии_даёт_404(пустые_организации, make_client):
    ответ = make_client(пустые_организации.a.admin).post(
        "/api/profile/rollback", {"number": 99}, format="json"
    )
    assert ответ.status_code == 404


def test_песочница_выдаёт_снимок_и_срок(пустые_организации, make_client):
    админ = make_client(пустые_организации.a.admin)
    админ.put("/api/profile/draft", {"payload": hk.profile()}, format="json")

    ответ = админ.post("/api/profile/sandbox", {}, format="json")

    assert ответ.status_code == 201, ответ.content[:200]
    тело = ответ.json()
    assert тело["snapshot_id"]
    assert тело["expires_at"]
    with organization_scope(str(пустые_организации.a.org.id)):
        assert SandboxSnapshot.objects.count() == 1
        # Версии при этом не появилось: проверка черновика её не создаёт
        # (К-2 п. 6).
        assert ProfileVersion.objects.count() == 0


def test_песочница_без_черновика_отвечает_понятно(пустые_организации, make_client):
    ответ = make_client(пустые_организации.a.admin).post(
        "/api/profile/sandbox", {}, format="json"
    )

    assert ответ.status_code == 409
    assert "черновика" in error_of(ответ)["message"].lower()


def test_пробный_диалог_не_попадает_в_список_рабочего_места(
    пустые_организации, make_client
):
    """К-2 п. 6: сотрудник разбирает обращения клиентов, а проверка черновика —
    не обращение. Попади она в список, сотрудник пошёл бы отвечать на разговор,
    который никто не вёл."""
    from axon.clients.models import Client
    from axon.core.dialog.aggregate import Dialog

    админ = make_client(пустые_организации.a.admin)
    админ.put("/api/profile/draft", {"payload": hk.profile()}, format="json")
    снимок_id = админ.post("/api/profile/sandbox", {}, format="json").json()[
        "snapshot_id"
    ]

    with organization_scope(str(пустые_организации.a.org.id)):
        карточка = Client.objects.create(full_name="Проверка настройки")
        диалог = Dialog.new()
        диалог.open(
            client_id=карточка.id,
            profile_version_id=снимок_id,
            channel="web",
            is_sandbox=True,
        )
        диалог.receive_message(text="проверка")
        диалог.commit()

    список = make_client(пустые_организации.a.admin).get("/api/dialogs").json()
    assert all(
        д["id"] != str(диалог.id) for д in список.get("items", список.get("results", []))
    ), "пробный разговор попал в список рабочего места"
