"""Изоляция объектов, появившихся на гейте 60 %: профили, очередь, кэш.

Задача R8-60-08. Проверки ISO-01..07 и 10..16 написаны для заявок, диалогов и
сообщений — то есть для того, что было к гейту 30 %. С тех пор появились версии
профиля, выгрузка, очередь ходов и снимки песочницы, и каждый из этих объектов
заводит собственный способ адресации: версия адресуется **номером**, а не
идентификатором; задача очереди получает организацию аргументом, а не из
запроса. Ни то, ни другое прежними проверками не покрыто.

Почему номер версии опаснее идентификатора. Идентификатор чужого объекта надо
откуда-то взять, а номер версии угадывать не нужно: первая версия есть у каждой
организации, и «версия №2» — это законный запрос, который у соседа существует,
а у меня нет. Ошибка в выборке здесь отдаёт не «объект по ссылке», а чужую
настройку по очевидному номеру.
"""

from __future__ import annotations

import ast
import uuid
from pathlib import Path

import pytest
from django.utils import timezone

from axon.core.profile.canonical import checksum
from axon.core.profile.schema_builder import SCHEMA_VERSION
from axon.core.tenancy import organization_scope
from axon.profiles.models import ProfileVersion
from tests.conftest import error_of

pytestmark = pytest.mark.django_db


def _вторая_версия(организация_id, пометка: str) -> ProfileVersion:
    """Опубликовать организации версию №2.

    Создаётся моделью, а не публикацией, по той же причине, что и стенд
    изоляции в `conftest`: проверка про выборку по номеру не должна краснеть от
    правки в классах запрета публикации.
    """
    with organization_scope(str(организация_id)):
        payload = {
            "schema_version": SCHEMA_VERSION,
            "meta": {
                "name": пометка,
                "locale": "ru-RU",
                "currency": "KGS",
                "timezone": "Asia/Bishkek",
                "money_scale": 2,
            },
            "company": {"legal_name": пометка},
            "services": [{"code": "base", "title": "Услуга", "unit": "item"}],
            "fields": [],
            "scenario": {"initial_stage": "greet", "stages": [], "transitions": []},
            "operations": [],
            "adapter": {"name": "hotel", "version": "1.0"},
        }
        return ProfileVersion.objects.create(
            number=2,
            schema_version=SCHEMA_VERSION,
            payload=payload,
            checksum=checksum(payload),
            status=ProfileVersion.Status.PUBLISHED,
            published_at=timezone.now(),
            note="стенд ISO-08",
        )


# ─────────────── ISO-08: профиль и версия соседа ───────────────


def test_iso08_номер_версии_соседа_не_выдаёт_его_настройку(world, make_client):
    """У B есть версия №2, у A её нет. Запрос A даёт `404`, а не документ B.

    Это главное в ISO-08: номера версий сквозные **внутри** организации, и
    выборка, забывшая про организацию, вернула бы на «версию №2» чужую — причём
    по запросу, который выглядит совершенно законно.
    """
    чужая = _вторая_версия(world.b.org.id, "Организация B, версия 2")

    клиент = make_client(world.a.admin)
    ответ = клиент.get("/api/profile/export?version=2")

    assert ответ.status_code == 404, (
        f"выгрузка чужой версии по номеру: {ответ.status_code}. "
        f"В теле {ответ.content[:200]!r}"
    )
    assert error_of(ответ)["code"] == "E_NOT_FOUND"
    тело = ответ.content.decode("utf-8", errors="replace")
    assert str(чужая.id) not in тело
    assert "Организация B, версия 2" not in тело


def test_iso08_свой_номер_версии_выдаёт_свою_настройку(world, make_client):
    """Контроль к предыдущей проверке: `404` обязан означать «нет такой версии»,
    а не «выгрузка сломана». Без этой пары первая проверка проходила бы и на
    всегда падающем маршруте."""
    _вторая_версия(world.b.org.id, "Организация B, версия 2")

    ответ = make_client(world.a.admin).get("/api/profile/export?version=1")

    assert ответ.status_code == 200, ответ.content[:200]
    assert ответ.json()["_export"]["version"] == 1


def test_iso08_история_версий_не_показывает_чужие(world, make_client):
    """Экран истории (S11) строится по списку, а не по номеру: отдельная
    выборка — отдельная возможность забыть про организацию."""
    чужая = _вторая_версия(world.b.org.id, "Организация B, версия 2")

    ответ = make_client(world.a.admin).get("/api/profile/versions")

    assert ответ.status_code == 200, ответ.content[:200]
    свои = {элемент["id"] for элемент in ответ.json()["items"]}
    assert str(чужая.id) not in свои
    assert свои == {str(world.a.profile_version_id)}


def test_iso08_откат_на_чужой_номер_версии_даёт_404(world, make_client):
    """Откат публикует новую версию с содержанием прежней. Промах по
    организации здесь не показал бы чужую настройку, а **присвоил** бы её:
    документ соседа стал бы действующим профилем организации."""
    _вторая_версия(world.b.org.id, "Организация B, версия 2")

    ответ = make_client(world.a.admin).post(
        "/api/profile/rollback", {"number": 2}, format="json"
    )

    assert ответ.status_code == 404, ответ.content[:200]
    with organization_scope(str(world.a.org.id)):
        assert ProfileVersion.objects.count() == 1, (
            "откат на несуществующий номер не должен создавать версию"
        )


# ─────────────── ISO-17: задача очереди работает в своей организации ───────────────


@pytest.fixture
def ход_соседа(world):
    """Ход, поставленный организацией B."""
    from axon.assistant.services import enqueue_turn
    from axon.core.dialog.aggregate import Dialog

    with organization_scope(str(world.b.org.id)):
        диалог = Dialog.new()
        диалог.open(
            client_id=world.b.client_card_id,
            profile_version_id=world.b.profile_version_id,
            channel="web",
        )
        сообщение = диалог.receive_message(text="Здравствуйте")
        диалог.commit()
        return enqueue_turn(
            dialog_id=диалог.id,
            inbound_message_id=сообщение,
            profile_version_id=world.b.profile_version_id,
        )


def test_iso17_воркер_не_проводит_чужой_ход(world, ход_соседа):
    """Организация приходит аргументом задачи, а идентификатор хода — тоже
    аргументом. Пара «чужой ход, своя организация» — это ровно то, что получится
    при подмене аргумента или при ошибке маршрутизации очереди.

    Ожидается `skipped`: воркер не нашёл хода в своей организации. Не исключение
    и не проведённый ход — потерянная задача в очереди норма, а чужой ответ
    клиенту — нет.
    """
    from axon.assistant.models import AssistantTurn
    from axon.workers.assistant import run_turn

    итог = run_turn(str(ход_соседа.id), str(world.a.org.id))

    assert итог == "skipped", f"воркер взялся за чужой ход: {итог}"
    with organization_scope(str(world.b.org.id)):
        assert AssistantTurn.objects.get(id=ход_соседа.id).state == (
            AssistantTurn.State.QUEUED
        ), "чужой ход изменён воркером другой организации"


def test_iso17_задача_без_организации_не_проводит_ход(world, ход_соседа):
    """Пустая организация в аргументе — не повод исполнить ход «как есть».

    Так выглядит задача, поставленная кодом, который забыл передать
    организацию: аргумент формально есть, а значения нет.
    """
    from axon.assistant.models import AssistantTurn
    from axon.workers.assistant import run_turn

    with pytest.raises(ValueError, match="организации"):
        run_turn(str(ход_соседа.id), "")

    with organization_scope(str(world.b.org.id)):
        assert AssistantTurn.objects.get(id=ход_соседа.id).state == (
            AssistantTurn.State.QUEUED
        ), "ход изменён задачей без организации"


#: Задачи, которым организация аргументом не нужна: они обходят организации сами
#: в системной области и работают с каждой в её собственном контексте.
СИСТЕМНЫЕ_ЗАДАЧИ = {"sweep_deadlines"}


def test_iso17_каждая_задача_очереди_принимает_организацию():
    """Проверка не поведения, а состава: новая задача обязана либо принимать
    организацию, либо попасть в список системных — осознанно, правкой этого
    списка, а не умолчанием.

    Без такой проверки дыра появляется молча: задача без организации выбирает
    данные вне контекста и получает их либо не получает в зависимости от того,
    кто её вызвал.
    """
    корень = Path(__file__).resolve().parents[1] / "axon"
    задачи: dict[str, list[str]] = {}
    for файл in корень.rglob("*.py"):
        if "migrations" in файл.parts:
            continue
        дерево = ast.parse(файл.read_text(encoding="utf-8"), filename=str(файл))
        for узел in ast.walk(дерево):
            if not isinstance(узел, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            украшения = [ast.unparse(у) for у in узел.decorator_list]
            if any("shared_task" in у or "app.task" in у for у in украшения):
                задачи[узел.name] = [а.arg for а in узел.args.args]

    assert задачи, "задачи очереди не найдены — проверка смотрит не туда"
    без_организации = sorted(
        имя
        for имя, аргументы in задачи.items()
        if "organization_id" not in аргументы and имя not in СИСТЕМНЫЕ_ЗАДАЧИ
    )
    assert без_организации == [], (
        f"задачи без организации в аргументах: {без_организации}. "
        "Либо добавьте аргумент, либо внесите в СИСТЕМНЫЕ_ЗАДАЧИ с объяснением"
    )


def test_iso17_организация_задачи_берётся_из_контекста_а_не_из_запроса(
    world, monkeypatch, django_capture_on_commit_callbacks
):
    """АИ-10 в постановке задачи: организация в `kwargs` — та, в которой идёт
    запрос. Значение из тела запроса попасть туда не может, потому что код его
    оттуда не читает, — и эта проверка следит, чтобы не начал."""
    from axon.assistant.services import enqueue_turn
    from axon.core.dialog.aggregate import Dialog

    поставленные: list[dict] = []
    monkeypatch.setattr(
        "axon.assistant.services.current_app",
        type(
            "Очередь",
            (),
            {"send_task": staticmethod(lambda имя, **прочее: поставленные.append(прочее))},
        ),
    )

    # Задача уходит после фиксации транзакции, а в тестах фиксации нет: без
    # этой обёртки колбэк не вызывается вовсе и проверка смотрела бы в пустоту.
    with django_capture_on_commit_callbacks(execute=True):
        with organization_scope(str(world.a.org.id)):
            диалог = Dialog.new()
            диалог.open(
                client_id=world.a.client_card_id,
                profile_version_id=world.a.profile_version_id,
                channel="web",
            )
            сообщение = диалог.receive_message(text="Здравствуйте")
            диалог.commit()
            enqueue_turn(
                dialog_id=диалог.id,
                inbound_message_id=сообщение,
                profile_version_id=world.a.profile_version_id,
            )

    assert поставленные, "задача не поставлена — проверять нечего"
    assert поставленные[0]["kwargs"]["organization_id"] == str(world.a.org.id)


# ─────────────── ISO-18: повторный запрос того же идентификатора ───────────────


def test_iso18_повторный_запрос_чужого_идентификатора_не_выдаёт_кэш(
    world, make_client
):
    """A читает свой объект, B дважды запрашивает тот же идентификатор.

    Второй запрос существен: кэш, заполненный ответом A, выдал бы его B именно
    на повторе. Поэтому проверяются оба ответа и их тела — одинаковый `404` без
    следов чужих данных.
    """
    адрес = f"/api/requests/{world.a.request_id}"

    свой = make_client(world.a.admin).get(адрес)
    assert свой.status_code == 200, "контроль не пройден: свой объект не читается"

    сосед = make_client(world.b.admin)
    первый = сосед.get(адрес)
    второй = сосед.get(адрес)

    assert первый.status_code == 404
    assert второй.status_code == 404, (
        f"повторный запрос дал {второй.status_code}: ответ соседа осел в кэше"
    )
    assert первый.content == второй.content
    assert str(world.a.org.id).encode() not in второй.content


#: Функции, которым память между вызовами разрешена: они не читают данные
#: организаций вовсе. Схема профиля собирается из кода и одинакова для всех.
#: Проверяльщик собирается по схеме из кода и аргументов не принимает вовсе:
#: данных организации в нём нет ни на входе, ни в памяти.
ПАМЯТЬ_РАЗРЕШЕНА = {"_validator"}


def test_iso18_память_между_вызовами_не_заводится_над_данными_организаций():
    """`lru_cache` на функции, читающей тенантные данные, — дыра без ключа:
    первый вызов наполняет память, второй отдаёт её кому угодно.

    Проверка состава, а не поведения, и это сознательно: поведенческая проверка
    покажет дыру только у той функции, которую ей назвали, а появится она у
    следующей.
    """
    корень = Path(__file__).resolve().parents[1] / "axon"
    подозрения: list[str] = []
    for файл in корень.rglob("*.py"):
        if "migrations" in файл.parts:
            continue
        дерево = ast.parse(файл.read_text(encoding="utf-8"), filename=str(файл))
        for узел in ast.walk(дерево):
            if not isinstance(узел, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            украшения = [ast.unparse(у) for у in узел.decorator_list]
            if not any("cache" in у for у in украшения):
                continue
            if узел.name in ПАМЯТЬ_РАЗРЕШЕНА:
                continue
            подозрения.append(f"{файл.relative_to(корень)}:{узел.name}")

    assert подозрения == [], (
        f"память между вызовами над непроверенной функцией: {подозрения}. "
        "Либо уберите, либо внесите в ПАМЯТЬ_РАЗРЕШЕНА, убедившись, что функция "
        "не читает данные организаций"
    )


# ─────────────── ISO-09: ссылка на чужой секрет ───────────────
#
# Выгрузка несёт `config_ref` — указатель на запись в хранилище секретов (К-1.3,
# АИ-2). Значения в файле нет, и этим проверка EXP-01 исчерпывается. ISO-09 — о
# другом: о том, что указатель на **чужую** запись нельзя принять как свой.
#
# Хранилища секретов на этом гейте нет, поэтому «B прочитал секрет A» сейчас
# проверить нечем. Отсюда и место отказа: не на разыменовании, которого ещё не
# существует, а на приёме документа. Приняв ссылку сегодня, систему пришлось бы
# чинить задним числом — профиль уже лежал бы в базе.


def _выгрузка_со_ссылкой(организация_id, ссылка: str) -> dict:
    """Опубликовать у организации профиль со ссылкой на секрет и выгрузить его."""
    from axon.adapters.hotel import testkit as hk
    from axon.adapters.registry import registry as adapters
    from axon.profiles import services

    with organization_scope(str(организация_id)):
        hk.seed()
        профиль = hk.profile()
        профиль["adapter"]["config_ref"] = ссылка
        services.publish(профиль, catalog=adapters)
        return services.export_profile()


def _привязка(организация_id, ссылка: str) -> None:
    """Завести у организации секрет с такой ссылкой."""
    from axon.profiles.models import AdapterBinding

    with organization_scope(str(организация_id)):
        AdapterBinding.objects.create(
            adapter_name="hotel", adapter_version="1.0", config_ref=ссылка
        )


@pytest.mark.django_db(transaction=True)
def test_iso09_импорт_ссылки_на_чужой_секрет_отклонён(
    пустые_организации, владельцем_базы
):
    """Главная проверка ISO-09: выгрузка A со ссылкой на секрет A, загрузка у B.

    До этой проверки импорт принимал такой документ и сохранял ссылку в
    черновик — слабость была записана прямо в докстринге EXP-05: «хранилища
    секретов ещё нет, проверить нечем». Проверять и правда нечем **на
    разыменовании**; на приёме — есть чем.
    """
    from axon.profiles.models import ProfileDraft
    from axon.profiles.services import ImportRejected
    from axon.adapters.registry import registry as adapters
    from axon.profiles import services

    документ = _выгрузка_со_ссылкой(пустые_организации.a.org.id, "secret://hotel/pms")

    with organization_scope(str(пустые_организации.b.org.id)):
        with pytest.raises(ImportRejected) as отказ:
            services.import_profile(документ, catalog=adapters)

        assert "secret://hotel/pms" in str(отказ.value)
        assert ProfileDraft.objects.count() == 0, (
            "отклонённый импорт оставил черновик: отказ обязан не оставлять следов"
        )


@pytest.mark.django_db(transaction=True)
def test_iso09_своя_ссылка_на_секрет_импорту_не_мешает(
    пустые_организации, владельцем_базы
):
    """Контроль: перенос настройки на свой же стенд, где секрет заведён, обязан
    проходить. Без этой пары предыдущая проверка проходила бы и на импорте,
    сломанном для всех ссылок разом."""
    from axon.adapters.registry import registry as adapters
    from axon.profiles import services

    документ = _выгрузка_со_ссылкой(пустые_организации.a.org.id, "secret://hotel/pms")
    _привязка(пустые_организации.b.org.id, "secret://hotel/pms")

    with organization_scope(str(пустые_организации.b.org.id)):
        черновик = services.import_profile(документ, catalog=adapters)

    assert черновик.payload["adapter"]["config_ref"] == "secret://hotel/pms"


@pytest.mark.django_db(transaction=True)
def test_iso09_чужая_привязка_своей_не_считается(
    пустые_организации, владельцем_базы
):
    """Секрет с той же ссылкой есть у A, у B — нет. Это и есть «ссылка на секрет
    другой организации» в чистом виде: строка существует, но не здесь."""
    from axon.profiles.services import ImportRejected
    from axon.adapters.registry import registry as adapters
    from axon.profiles import services

    документ = _выгрузка_со_ссылкой(пустые_организации.a.org.id, "secret://hotel/pms")
    _привязка(пустые_организации.a.org.id, "secret://hotel/pms")

    with organization_scope(str(пустые_организации.b.org.id)):
        with pytest.raises(ImportRejected):
            services.import_profile(документ, catalog=adapters)


def test_iso09_отказ_через_http_объясним_и_не_выдаёт_значения(world, make_client):
    """Администратор грузит файл руками: отказ обязан сказать, что делать.

    И обязан не содержать ничего, кроме самой ссылки: значение секрета в тексте
    ошибки — тот же вынос наружу, только через другой канал.
    """
    from axon.adapters.hotel import testkit as hk
    from axon.core.profile.canonical import checksum as сумма_профиля
    from axon.core.profile.secrets import scan_secrets

    with organization_scope(str(world.a.org.id)):
        hk.seed()
        профиль = hk.profile()
    профиль["adapter"]["config_ref"] = "secret://hotel/pms"
    документ = {
        "_export": {
            "schema_version": SCHEMA_VERSION,
            "checksum": сумма_профиля(профиль),
            "version": 1,
        },
        "profile": профиль,
    }

    ответ = make_client(world.a.admin).post(
        "/api/profile/import", документ, format="json"
    )

    assert ответ.status_code == 400, ответ.content[:300]
    тело = ответ.content.decode("utf-8", errors="replace")
    assert "secret://hotel/pms" in тело, "отказ не называет ссылку — чинить нечего"
    assert scan_secrets(тело, only_unambiguous=True) == []
