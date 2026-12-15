"""Веб-чат клиента и канал событий (К-12, ADR-0013, ADR-0002, критерий 30.7).

Главное, что здесь проверяется, — не «сообщение дошло», а две вещи, которые
ломаются молча:

* **аудитория события.** Клиент не должен получать внутренних идентификаторов
  сотрудников и служебных подробностей. Ошибка здесь не вызывает ни отказа, ни
  исключения — просто в чат клиенту уходит лишнее поле, и заметить это можно
  только проверкой;
* **организация берётся из сессии, а не из запроса** (АИ-10). Клиент не называет
  ни организацию, ни диалог: их даёт сессия, поэтому подменять нечего. Тест
  проверяет, что подменить действительно нечем.
"""

from __future__ import annotations

import json
import uuid

import pytest

from axon.api import channel
from axon.clients.models import COOKIE_NAME, ClientSession
from axon.core.dialog.aggregate import Dialog
from axon.core.events.models import load
from axon.core.tenancy import organization_scope
from tests.conftest import body_text, error_of

pytestmark = pytest.mark.django_db


# ---------------------------------------------------------------------------
# Полнота таблицы аудитории: сторож обязательства
# ---------------------------------------------------------------------------


def test_канал_знает_аудиторию_каждого_события_диалога():
    """Событие без объявленной аудитории не рассылается — значит, молча теряется.

    События не перечислены списком нарочно: список пришлось бы помнить, а
    забытая строка в нём и есть та ошибка, которую тест должен ловить. Вместо
    списка берутся все события, которые умеет применять сам агрегат диалога.
    """
    умеет = {
        имя[len("_apply_") :].replace("_", ".")
        for имя in dir(Dialog)
        if имя.startswith("_apply_")
    }
    assert умеет, "контроль не пройден: у агрегата диалога не найдено обработчиков"

    не_описаны = sorted(умеет - set(channel.АУДИТОРИЯ))
    assert not не_описаны, (
        f"События диалога без объявленной аудитории канала: {не_описаны}. "
        f"Добавьте их в axon/api/channel.py — иначе они не дойдут ни до кого"
    )


def test_клиент_не_получает_служебных_событий_и_идентификаторов(world):
    """ADR-0002: перехват клиент не получает вовсе, идентификаторы — тоже."""
    with organization_scope(world.a.org.id):
        диалог = Dialog.load(world.a.dialog_id)
        диалог.take_over(user_id=str(world.a.staff.id))
        диалог.send_staff_message(text="Отвечает сотрудник", user_id=str(world.a.staff.id))
        диалог.commit()
        записи = load(Dialog.aggregate_type, world.a.dialog_id)

    по_типу = {з.event_type: з for з in записи}
    assert "dialog.taken" in по_типу, "контроль: перехват записан в журнал"

    # Перехват клиенту не положен совсем.
    assert channel.for_audience(по_типу["dialog.taken"], channel.CLIENT) is None
    assert channel.for_audience(по_типу["dialog.taken"], channel.STAFF) is not None

    # В сообщении сотрудника клиент видит роль автора, но не его идентификатор.
    сообщение = [з for з in записи if з.event_type == "message.sent"][-1]
    для_клиента = channel.for_audience(сообщение, channel.CLIENT)
    текст = json.dumps(для_клиента, ensure_ascii=False)
    assert str(world.a.staff.id) not in текст, (
        f"Идентификатор сотрудника ушёл клиенту: {текст}"
    )
    assert "message_id" not in для_клиента, "клиенту ушёл служебный идентификатор"
    assert для_клиента["author"] == "staff"

    # Сотруднику идентификаторы нужны и приходят.
    для_сотрудника = channel.for_audience(сообщение, channel.STAFF)
    assert str(world.a.staff.id) in json.dumps(для_сотрудника, ensure_ascii=False)


def test_причина_передачи_диалога_клиенту_не_раскрывается(world):
    with organization_scope(world.a.org.id):
        диалог = Dialog.load(world.a.dialog_id)
        диалог.handoff(reason_code="out_of_scope")
        диалог.commit()
        передача = [
            з
            for з in load(Dialog.aggregate_type, world.a.dialog_id)
            if з.event_type == "dialog.handoff"
        ][-1]

    для_клиента = channel.for_audience(передача, channel.CLIENT)
    assert "out_of_scope" not in json.dumps(для_клиента, ensure_ascii=False)
    assert channel.for_audience(передача, channel.STAFF)["reason_code"] == "out_of_scope"


# ---------------------------------------------------------------------------
# Сессия чата
# ---------------------------------------------------------------------------


def test_чат_открывается_по_ключу_виджета_и_выдаёт_защищённый_cookie(world, make_client):
    клиент = make_client()
    ответ = клиент.post(
        "/api/chat/session",
        {"widget_key": world.a.org.widget_key},
        format="json",
    )
    assert ответ.status_code == 201, body_text(ответ)

    cookie = ответ.cookies[COOKIE_NAME]
    assert cookie["httponly"], "cookie сессии читается скриптами страницы"
    assert cookie["samesite"].lower() == "lax"

    # Организация взята из ключа виджета, а не из запроса, и сессия оказалась
    # в организации A вместе со своим диалогом. Выборка идёт в контексте: вне
    # него менеджер отказывает, и это правильно.
    with organization_scope(world.a.org.id):
        сессия = ClientSession.objects.get()
    assert сессия.organization_id == world.a.org.id
    assert str(сессия.dialog_id) == ответ.data["dialog_id"]
    # Самого токена в базе нет, только отпечаток.
    assert cookie.value not in сессия.token_hash
    assert len(сессия.token_hash) == 64


@pytest.mark.parametrize("ключ", ["", "не-существует", "00000000000000000000000000000000"])
def test_негодный_ключ_виджета_не_открывает_чат(world, make_client, ключ):
    ответ = make_client().post("/api/chat/session", {"widget_key": ключ}, format="json")
    assert ответ.status_code == 400
    assert error_of(ответ)["code"] == "E_VALIDATION"


def test_отключённая_организация_не_открывает_чат(world, make_client):
    world.a.org.is_active = False
    world.a.org.save(update_fields=["is_active"])
    ответ = make_client().post(
        "/api/chat/session", {"widget_key": world.a.org.widget_key}, format="json"
    )
    assert ответ.status_code == 400, body_text(ответ)
    # Ответ тот же, что у несуществующего ключа: иначе перебором выяснялось бы,
    # какие организации существуют.
    другой = make_client().post(
        "/api/chat/session", {"widget_key": "не-существует"}, format="json"
    )
    assert ответ.content == другой.content


@pytest.mark.parametrize("адрес", ["/api/chat/messages", "/api/chat/stream"])
def test_без_cookie_сессии_чат_закрыт(world, make_client, адрес):
    ответ = make_client().get(адрес)
    assert ответ.status_code == 401
    assert error_of(ответ)["code"] == "E_AUTH"


def test_поддельный_токен_сессии_не_открывает_чат(world, make_client):
    клиент = make_client()
    клиент.cookies[COOKIE_NAME] = uuid.uuid4().hex * 2
    ответ = клиент.get("/api/chat/messages")
    assert ответ.status_code == 401


# ---------------------------------------------------------------------------
# Обмен сообщениями
# ---------------------------------------------------------------------------


def _открыть_чат(make_client, org):
    клиент = make_client()
    ответ = клиент.post("/api/chat/session", {"widget_key": org.widget_key}, format="json")
    assert ответ.status_code == 201, body_text(ответ)
    return клиент, uuid.UUID(ответ.data["dialog_id"])


def test_клиент_пишет_и_читает_только_свой_диалог(world, make_client):
    клиент, dialog_id = _открыть_чат(make_client, world.a.org)

    отправка = клиент.post("/api/chat/messages", {"text": "Здравствуйте"}, format="json")
    # 202: сообщение принято, ход ассистента поставлен в очередь (К-4).
    assert отправка.status_code == 202, body_text(отправка)

    чтение = клиент.get("/api/chat/messages")
    assert чтение.status_code == 200
    тексты = [m["text"] for m in чтение.data["items"]]
    assert "Здравствуйте" in тексты

    # Диалог в адресе не принимается: его неоткуда подменить. Попытка указать
    # чужой диалог параметром ничего не меняет.
    подмена = клиент.get(f"/api/chat/messages?dialog_id={world.b.dialog_id}")
    assert подмена.status_code == 200
    assert [m["text"] for m in подмена.data["items"]] == тексты
    assert world.b.canary not in body_text(подмена)


def test_пустое_сообщение_отвергается(world, make_client):
    клиент, _ = _открыть_чат(make_client, world.a.org)
    for значение in ("", "   ", None):
        ответ = клиент.post("/api/chat/messages", {"text": значение}, format="json")
        assert ответ.status_code == 400, f"{значение!r}: {ответ.status_code}"


def test_сотрудник_перехватывает_и_отвечает_в_чат(world, make_client):
    """Обмен в обе стороны: клиент пишет, сотрудник перехватывает и отвечает."""
    чат, dialog_id = _открыть_чат(make_client, world.a.org)
    чат.post("/api/chat/messages", {"text": "Нужен номер"}, format="json")

    рабочее_место = make_client(world.a.staff)
    перехват = рабочее_место.post(f"/api/dialogs/{dialog_id}/takeover", {}, format="json")
    assert перехват.status_code == 200, body_text(перехват)
    assert перехват.data["assigned_to_human"] == str(world.a.staff.id)

    ответ = рабочее_место.post(
        f"/api/dialogs/{dialog_id}/staff-messages",
        {"text": "Подберу варианты"},
        format="json",
    )
    assert ответ.status_code == 201, body_text(ответ)

    # Клиент видит ответ сотрудника, но не его идентификатор.
    чтение = чат.get("/api/chat/messages")
    тексты = [m["text"] for m in чтение.data["items"]]
    assert "Подберу варианты" in тексты
    assert str(world.a.staff.id) not in body_text(чтение)


def test_сотрудник_чужой_организации_не_перехватит_диалог(world, make_client):
    """Порядок проверок: чужой диалог даёт 404, а не 403."""
    _, dialog_id = _открыть_чат(make_client, world.a.org)
    чужой = make_client(world.b.staff)
    for адрес, тело in (
        (f"/api/dialogs/{dialog_id}/takeover", {}),
        (f"/api/dialogs/{dialog_id}/staff-messages", {"text": "привет"}),
    ):
        ответ = чужой.post(адрес, тело, format="json")
        assert ответ.status_code == 404, f"{адрес}: {ответ.status_code}"
        assert error_of(ответ)["code"] == "E_NOT_FOUND"


# ---------------------------------------------------------------------------
# Поток событий
# ---------------------------------------------------------------------------


def _прочитать_поток(ответ, предел: int = 50) -> list[str]:
    """Собрать кадры потока, не дожидаясь его естественного конца."""
    кадры = []
    поток = ответ.streaming_content
    try:
        for кусок in поток:
            кадры.append(кусок.decode("utf-8"))
            if len(кадры) >= предел:
                break
    finally:
        ответ.close()
    return кадры


@pytest.fixture
def быстрый_поток(monkeypatch):
    """Поток без ожиданий: иначе тест ждал бы опроса и предельного времени."""
    monkeypatch.setattr(channel, "POLL_SECONDS", 0)
    monkeypatch.setattr(channel, "MAX_STREAM_SECONDS", 0.5)
    monkeypatch.setattr(channel, "HEARTBEAT_SECONDS", 1000)


def test_канал_отдаёт_события_диалога_сотруднику(world, make_client, быстрый_поток):
    чат, dialog_id = _открыть_чат(make_client, world.a.org)
    чат.post("/api/chat/messages", {"text": "Первое"}, format="json")
    чат.post("/api/chat/messages", {"text": "Второе"}, format="json")

    ответ = make_client(world.a.staff).get(f"/api/dialogs/{dialog_id}/stream")
    assert ответ.status_code == 200
    assert ответ["Content-Type"] == "text/event-stream"

    текст = "".join(_прочитать_поток(ответ))
    assert "Первое" in текст and "Второе" in текст
    assert "event: message.created" in текст
    # Номер события обязателен: по нему браузер догоняет пропущенное.
    assert "id: " in текст


def test_канал_догоняет_с_указанного_номера(world, make_client, быстрый_поток):
    чат, dialog_id = _открыть_чат(make_client, world.a.org)
    чат.post("/api/chat/messages", {"text": "Первое"}, format="json")
    второе = чат.post("/api/chat/messages", {"text": "Второе"}, format="json")

    # Подписка с номером первого сообщения: второе обязано прийти, первое — нет.
    рабочее_место = make_client(world.a.staff)
    ответ = рабочее_место.get(
        f"/api/dialogs/{dialog_id}/stream", HTTP_LAST_EVENT_ID=str(второе.data["version"] - 1)
    )
    текст = "".join(_прочитать_поток(ответ))
    assert "Второе" in текст
    assert "Первое" not in текст, "догон отдал уже полученное событие"


def test_канал_клиента_не_отдаёт_перехват(world, make_client, быстрый_поток):
    чат, dialog_id = _открыть_чат(make_client, world.a.org)
    make_client(world.a.staff).post(f"/api/dialogs/{dialog_id}/takeover", {}, format="json")

    ответ = чат.get("/api/chat/stream")
    assert ответ.status_code == 200
    текст = "".join(_прочитать_поток(ответ))
    assert "dialog.taken" not in текст, "клиенту ушло событие перехвата"
    assert str(world.a.staff.id) not in текст, "клиенту ушёл идентификатор сотрудника"


def test_канал_чужого_диалога_даёт_404(world, make_client, быстрый_поток):
    ответ = make_client(world.a.staff).get(f"/api/dialogs/{world.b.dialog_id}/stream")
    assert ответ.status_code == 404
    выдуманный = make_client(world.a.staff).get(f"/api/dialogs/{uuid.uuid4()}/stream")
    assert выдуманный.status_code == 404
    assert ответ.content == выдуманный.content


def test_слишком_старый_номер_события_просит_перезагрузку(world, make_client, быстрый_поток, monkeypatch):
    """ADR-0002: события старше суток не догоняются."""
    чат, dialog_id = _открыть_чат(make_client, world.a.org)
    чат.post("/api/chat/messages", {"text": "Первое"}, format="json")

    monkeypatch.setattr(channel, "CATCHUP_LIMIT", channel.timezone.timedelta(seconds=-1))
    ответ = make_client(world.a.staff).get(
        f"/api/dialogs/{dialog_id}/stream", HTTP_LAST_EVENT_ID="1"
    )
    текст = "".join(_прочитать_поток(ответ))
    assert "event: reload" in текст, текст[:200]


def test_повторное_открытие_чата_продолжает_тот_же_диалог(world, make_client):
    """К-12 п. 4: новый диалог — следствие потери cookie, а не перезагрузки.

    Без этого каждое обновление страницы чата заводило бы новую карточку
    клиента, новый диалог и новую сессию, а переписка начиналась бы заново —
    и это выглядело бы как потеря сообщений.
    """
    клиент, диалог = _открыть_чат(make_client, world.a.org)
    клиент.post("/api/chat/messages", {"text": "Первое"}, format="json")

    повтор = клиент.post(
        "/api/chat/session",
        {"widget_key": world.a.org.widget_key},
        format="json",
    )
    assert повтор.status_code == 200, body_text(повтор)
    assert повтор.data["dialog_id"] == str(диалог), "перезагрузка завела новый диалог"

    with organization_scope(world.a.org.id):
        assert ClientSession.objects.count() == 1, "создана вторая сессия"

    # Переписка на месте.
    тексты = [m["text"] for m in клиент.get("/api/chat/messages").data["items"]]
    assert "Первое" in тексты


def test_чат_работает_в_браузере_где_уже_вошёл_сотрудник(world, make_client):
    """Две поверхности, два источника организации (К-12).

    Это не выдуманный случай: открыть чат клиента рядом с рабочим местом —
    первое, что делают при проверке работы. В одном браузере cookie общие,
    поэтому запрос чата приносит и сессию сотрудника. Организацию чата при
    этом задаёт только его собственный токен.

    До исправления посредник брал организацию из учётной записи сотрудника, и
    обработчик чата падал с внутренней ошибкой.
    """
    клиент = make_client(world.a.staff)  # вошёл как сотрудник
    открытие = клиент.post(
        "/api/chat/session",
        {"widget_key": world.b.org.widget_key},  # чат ДРУГОЙ организации
        format="json",
    )
    assert открытие.status_code == 201, body_text(открытие)

    # Сессия чата принадлежит организации ключа виджета, а не организации
    # вошедшего сотрудника.
    with organization_scope(world.b.org.id):
        сессия = ClientSession.objects.get()
        assert сессия.organization_id == world.b.org.id

    # И переписка идёт в диалоге чата, а не в данных сотрудника.
    отправка = клиент.post("/api/chat/messages", {"text": "Вопрос"}, format="json")
    # 202, а не 201: сообщение принято, а ответ на него будет позже и придёт
    # каналом (К-4). Номер хода возвращается для индикации ожидания.
    assert отправка.status_code == 202, body_text(отправка)
    assert отправка.json()["turn_id"], "ход ассистента не поставлен в очередь"
    тексты = [m["text"] for m in клиент.get("/api/chat/messages").data["items"]]
    assert тексты == ["Вопрос"]


def test_cookie_чата_не_влияет_на_рабочее_место(world, make_client):
    """Обратная сторона того же разделения: сессия чата не подменяет организацию
    сотрудника на разделах рабочего места."""
    клиент = make_client(world.a.staff)
    клиент.post(
        "/api/chat/session", {"widget_key": world.b.org.widget_key}, format="json"
    )

    ответ = клиент.get("/api/requests?limit=50")
    assert ответ.status_code == 200
    организации = {
        str(r["aggregate_id"]) for r in ответ.data["results"]
    }
    assert организации <= world.a.request_ids, (
        "список заявок сотрудника изменился из-за cookie чата"
    )
    assert world.b.canary not in body_text(ответ)


def test_сообщение_принято_даже_если_ход_не_поставился(world, make_client, monkeypatch):
    """Принятое сообщение не отменяется сбоем планирования (журнал Р-38).

    Сообщение клиента записывается в диалог **до** постановки хода — иначе ход
    ссылался бы на сообщение, которого ещё нет. Значит, отвечать на запрос
    ошибкой после записи нельзя: клиент увидит отказ, повторит отправку, и в
    диалоге окажутся две копии одной реплики. Ровно это и случилось на стенде:
    четыре копии подряд.

    Сбой здесь вносится подменой, а не испорченными данными, и это не упрощение.
    Настоящая причина на стенде — диалог, закреплённый за версией профиля,
    которой нет (наследство заглушки Р-27). Воспроизвести такой диалог заново
    уже нельзя: агрегат не откроет диалог с несуществующей версией, а журнал
    событий не даст переписать запись задним числом. Защита сработала в обе
    стороны, и проверять остаётся то, что от обработчика и требуется: **любой**
    сбой постановки хода не отменяет принятого сообщения.
    """
    from axon.core.events.models import load as load_events

    клиент, dialog_id = _открыть_чат(make_client, world.a.org)

    def не_ставится(**kwargs):
        raise RuntimeError("очередь недоступна")

    monkeypatch.setattr("axon.api.chat.enqueue_turn", не_ставится)

    отправка = клиент.post(
        "/api/chat/messages", {"text": "Здравствуйте"}, format="json"
    )

    # Сообщение принято, ответа ассистента не будет, диалог ушёл человеку.
    assert отправка.status_code == 202, body_text(отправка)
    assert отправка.json()["turn_id"] is None
    with organization_scope(world.a.org.id):
        события = [
            з.event_type for з in load_events(Dialog.aggregate_type, dialog_id)
        ]
        assert события.count("message.received") == 1, "сообщение записано дважды"
        assert "dialog.handoff" in события, "диалог не передан сотруднику"

    # Повтор не плодит ни копий сообщения, ни передач.
    assert клиент.post(
        "/api/chat/messages", {"text": "Ещё раз"}, format="json"
    ).status_code == 202
    with organization_scope(world.a.org.id):
        события = [
            з.event_type for з in load_events(Dialog.aggregate_type, dialog_id)
        ]
        assert события.count("message.received") == 2
        assert события.count("dialog.handoff") == 1


def test_ключ_чужой_организации_начинает_новый_разговор(world, make_client):
    """Cookie чата общий на браузер, а компании разные (журнал Р-39).

    Посетитель недавно писал в чат одной компании, потом открыл страницу
    другой. Продолжить прежний разговор нельзя: он идёт с первой компанией, и
    вторая его сообщений не увидит никогда — человек будет писать в пустоту.
    """
    from axon.clients.models import ClientSession

    клиент, диалог_а = _открыть_чат(make_client, world.a.org)

    # Тот же браузер, тот же cookie — но ключ другой организации.
    ответ = клиент.post(
        "/api/chat/session",
        {"widget_key": world.b.org.widget_key},
        format="json",
    )

    assert ответ.status_code == 201, body_text(ответ)
    диалог_б = uuid.UUID(ответ.data["dialog_id"])
    assert диалог_б != диалог_а, "разговор продолжился с чужой компанией"

    # Новая сессия принадлежит той организации, чей виджет открыт.
    with organization_scope(world.b.org.id):
        сессия = ClientSession.objects.get(dialog_id=диалог_б)
        assert сессия.organization_id == world.b.org.id

    # Прежний разговор не тронут: он остался у первой компании.
    with organization_scope(world.a.org.id):
        assert ClientSession.objects.filter(dialog_id=диалог_а).exists()

    # Дальше переписка идёт во второй организации.
    отправка = клиент.post(
        "/api/chat/messages", {"text": "Здравствуйте"}, format="json"
    )
    assert отправка.status_code == 202, body_text(отправка)
    with organization_scope(world.b.org.id):
        from axon.core.events.models import load as load_events

        события = [
            з.event_type for з in load_events(Dialog.aggregate_type, диалог_б)
        ]
        assert события.count("message.received") == 1


def test_тот_же_ключ_продолжает_разговор(world, make_client):
    """Перезагрузка страницы потерей cookie не является (К-12 п. 4)."""
    клиент, диалог = _открыть_чат(make_client, world.a.org)

    повтор = клиент.post(
        "/api/chat/session",
        {"widget_key": world.a.org.widget_key},
        format="json",
    )

    assert повтор.status_code == 200, body_text(повтор)
    assert uuid.UUID(повтор.data["dialog_id"]) == диалог


def test_rt_событие_сообщения_несёт_номер_как_и_список(world, make_client, быстрый_поток):
    """Форма сообщения в канале и в списке обязана совпадать (журнал Р-66).

    Страница отличает новое сообщение от показанного по номеру. Канал его не
    присылал, и второе сообщение подряд выглядело повтором первого: веб-чат
    показывал первую реплику и молчал на все следующие. Проверки этого не
    ловили — они сверяли текст, а текст приходил исправно.
    """
    import json

    чат, dialog_id = _открыть_чат(make_client, world.a.org)
    чат.post("/api/chat/messages", {"text": "Первое"}, format="json")
    чат.post("/api/chat/messages", {"text": "Второе"}, format="json")

    # Список читается до потока: по его завершении соединение с базой
    # закрывается, и следующий запрос в том же тесте падает связью, а не
    # существом проверки.
    список = чат.get("/api/chat/messages").json()["items"]

    ответ = чат.get("/api/chat/stream", HTTP_LAST_EVENT_ID="0")
    кадры = "".join(_прочитать_поток(ответ))

    данные = [
        json.loads(строка[len("data: ") :])
        for строка in кадры.splitlines()
        if строка.startswith("data: ")
    ]
    сообщения = [д for д in данные if д.get("text") in ("Первое", "Второе")]
    assert len(сообщения) == 2, f"в канале не оба сообщения: {сообщения}"

    номера = [д.get("version") for д in сообщения]
    assert all(н is not None for н in номера), (
        f"сообщение канала без номера: {сообщения}. Страница сочтёт второе "
        "сообщение повтором первого и не покажет его"
    )
    assert len(set(номера)) == 2, f"номера совпали у разных сообщений: {номера}"

    # Та же форма, что у списка сообщений: иначе у страницы два представления
    # одного и того же.
    assert {д["version"] for д in сообщения} <= {э["version"] for э in список}


def test_открытие_чата_называет_организацию_для_клиента(world, make_client):
    """Виджет должен сказать клиенту, куда он пишет (найдено показом 16.12.2026).

    Имя берётся из профиля, а не из записи организации: в профиле лежит
    название **для клиента**, в записи — внутреннее имя, по которому
    организацию различают в системе. Показывать посетителю надо первое.
    """
    чат, _ = _открыть_чат(make_client, world.a.org)

    # Повторное открытие (перезагрузка страницы) обязано называть то же имя:
    # иначе заголовок пропадал бы при каждом обновлении чата.
    снова = чат.post("/api/chat/session", {}, format="json")

    assert снова.status_code == 200
    assert "organization_name" in снова.json(), (
        "ответ не называет организацию: заголовок виджета останется общим"
    )


# ─────────── RT: канал открывается настоящим браузером ───────────
#
# Эти две проверки появились после прокликивания интерфейса живым браузером
# (журнал Р-65). Прежние проверки канала обращались к нему тестовым клиентом,
# который шлёт `Accept: */*`, и подбор отображения останавливался на JSON.
# `EventSource` в браузере шлёт `Accept: text/event-stream`, и DRF отвечал
# `406` ещё до метода: канал не открывался, веб-чат не показывал ни своих
# сообщений, ни ответов ассистента.
#
# Поэтому здесь заголовок задаётся явно. Без него проверка проходит и на
# сломанном канале — то есть не проверяет ничего.


def test_rt_канал_чата_открывается_с_заголовком_браузера(
    world, make_client, быстрый_поток
):
    чат, _ = _открыть_чат(make_client, world.a.org)

    ответ = чат.get("/api/chat/stream", HTTP_ACCEPT="text/event-stream")

    assert ответ.status_code == 200, (
        f"канал не открылся: {ответ.status_code}. Браузер шлёт именно такой "
        "Accept, и 406 здесь означает неработающий веб-чат"
    )
    assert ответ["Content-Type"].startswith("text/event-stream")


def test_rt_канал_рабочего_места_открывается_с_заголовком_браузера(
    world, make_client, быстрый_поток
):
    _, dialog_id = _открыть_чат(make_client, world.a.org)

    ответ = make_client(world.a.staff).get(
        f"/api/dialogs/{dialog_id}/stream", HTTP_ACCEPT="text/event-stream"
    )

    assert ответ.status_code == 200, (
        f"канал рабочего места не открылся: {ответ.status_code}"
    )
    assert ответ["Content-Type"].startswith("text/event-stream")
