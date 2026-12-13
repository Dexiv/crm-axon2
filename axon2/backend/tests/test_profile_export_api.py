"""Выгрузка и загрузка профиля через HTTP: права и коды ответов (критерий 60.4).

Отделено от `test_profile_export.py` нарочно: там проверяется, **что** попадает
в файл, здесь — **кому** он достаётся и что организация видит при отказе. Это
разные уровни и разная цена ошибки. Ошибка первого уровня отдаёт секрет наружу;
ошибка второго — отдаёт файл не тому или прячет от администратора причину, по
которой он ничего не получил.

Проверяется через HTTP, а не вызовом службы: право живёт в политике маршрута, и
служба про него не знает вовсе. Проверка на уровне службы показала бы, что
«функция работает», и ничего не сказала бы о том, кому она доступна.
"""

from __future__ import annotations

import pytest

from axon.adapters.hotel import testkit as hk
from axon.adapters.registry import registry as adapters
from axon.core.tenancy import organization_scope
from axon.profiles import services
from tests.conftest import error_of


# ─────────────── EXP-07: кому открыта выгрузка ───────────────
#
# Проверяется через HTTP, а не вызовом службы: право живёт в политике маршрута,
# и служба про него не знает вовсе. Проверка на уровне службы показала бы, что
# «функция работает», и ничего не сказала бы о том, кому она доступна.


@pytest.mark.django_db
def test_exp07_выгрузка_закрыта_сотруднику_и_клиенту(world, make_client):
    """EXP-07: выгрузка — полная настройка организации, а не раздел рабочего места.

    Сотруднику открыт список заявок, но не устройство организации: для
    конкурента этот файл — готовая копия настройки.
    """
    for роль in ("staff", "client"):
        ответ = make_client(getattr(world.a, роль)).get("/api/profile/export")
        assert ответ.status_code == 403, f"роль {роль}: {ответ.status_code} вместо 403"


@pytest.mark.django_db
def test_exp07_выгрузка_без_сессии_не_выдаётся(world, make_client):
    """Без сессии — `401 E_AUTH`, и это не то же самое, что `403`: роли нет
    вовсе, и сказать «вам не положено» пока нечему."""
    ответ = make_client().get("/api/profile/export")
    assert ответ.status_code == 401
    assert error_of(ответ)["code"] == "E_AUTH"


@pytest.mark.django_db
def test_exp07_загрузка_закрыта_всем_кроме_администратора(world, make_client):
    """Загрузка заменяет настройку организации целиком — тем более не раздел
    рабочего места."""
    for роль in ("staff", "client"):
        ответ = make_client(getattr(world.a, роль)).post(
            "/api/profile/import", {}, format="json"
        )
        assert ответ.status_code == 403, f"роль {роль}: {ответ.status_code} вместо 403"


@pytest.mark.django_db
def test_администратору_выгрузка_отдаётся_файлом(world, make_client):
    """Файл сохраняют и пересылают, а не читают в браузере: отсюда
    `attachment`. Он же закрывает показ чужого JSON как страницы."""
    ответ = make_client(world.a.admin).get("/api/profile/export")

    assert ответ.status_code == 200, ответ.content[:200]
    assert ответ["Content-Disposition"].startswith("attachment;")
    assert set(ответ.json()) == {"_export", "profile"}


@pytest.mark.django_db
def test_загрузка_создаёт_черновик_и_возвращает_его_номер(world, make_client):
    """Круг через HTTP: выгрузили у себя, загрузили обратно — вышел черновик."""
    with organization_scope(str(world.a.org.id)):
        services.publish(hk.profile(), catalog=adapters)

    админ = make_client(world.a.admin)
    документ = админ.get("/api/profile/export").json()

    ответ = админ.post("/api/profile/import", документ, format="json")

    assert ответ.status_code == 201, ответ.content[:300]
    assert ответ.json()["revision"] >= 1


@pytest.mark.django_db
def test_выгрузка_непубликуемой_версии_импортом_не_принимается(world, make_client):
    """Стенд публикует версию в обход проверок, и это не случайность фикстуры, а
    полезный случай: версия с пустым списком полей существовать может.

    Выгрузка такую версию отдаёт — она описывает то, что есть. Импорт отвергает
    — он обязан создать черновик, годный к публикации. Расхождения тут нет:
    выгрузка отвечает за «что в системе», импорт — за «что можно принять».
    """
    админ = make_client(world.a.admin)
    документ = админ.get("/api/profile/export").json()
    assert документ["profile"]["fields"] == []

    ответ = админ.post("/api/profile/import", документ, format="json")

    assert ответ.status_code == 400
    assert "fields" in error_of(ответ)["details"]["profile"]


@pytest.mark.django_db
def test_загрузка_постороннего_json_отвергается_с_указанием_поля(world, make_client):
    """Человек грузит файл руками, и ошибиться файлом — обычное дело.
    Ответ обязан сказать, что не так, а не «ошибка валидации»."""
    ответ = make_client(world.a.admin).post(
        "/api/profile/import", {"что-то": "другое"}, format="json"
    )

    assert ответ.status_code == 400
    ошибка = error_of(ответ)
    assert ошибка["code"] == "E_VALIDATION"
    assert "profile" in ошибка["details"]


@pytest.mark.django_db
def test_запрос_несуществующей_версии_даёт_404_а_не_чужую(world, make_client):
    """`404`, а не `400`: номер правильный, его просто нет в этой организации."""
    ответ = make_client(world.a.admin).get("/api/profile/export?version=99")
    assert ответ.status_code == 404
    assert error_of(ответ)["code"] == "E_NOT_FOUND"


@pytest.mark.django_db
def test_неопубликованный_профиль_даёт_409_с_понятной_причиной(
    пустые_организации, make_client
):
    """Мастеру надо сказать «опубликуйте профиль», а не «неверный параметр»:
    это состояние, которое человек исправляет действием, а не правкой запроса."""
    ответ = make_client(пустые_организации.a.admin).get("/api/profile/export")
    assert ответ.status_code == 409
    assert error_of(ответ)["code"] == "E_CONFLICT"
    assert "не опубликован" in error_of(ответ)["message"]


# ─────────────── Коды ответов API (найдено ревью) ───────────────


@pytest.mark.django_db
def test_находка_сканера_не_выглядит_сбоем_сервера(world, make_client):
    """`400` с причиной, а не `500` «внутренняя ошибка».

    Это ошибка в данных организации, и администратор может её исправить — но
    только если увидит причину. Отказ, выглядящий сбоем сервера, отправляет
    человека писать в поддержку вместо того, чтобы убрать строку из профиля.
    """
    with organization_scope(str(world.a.org.id)):
        профиль = hk.profile()
        профиль["company"]["description"] = "ключ AIza" + "D" * 35
        services.publish(профиль, catalog=adapters)

    ответ = make_client(world.a.admin).get("/api/profile/export")

    assert ответ.status_code == 400, ответ.content[:200]
    ошибка = error_of(ответ)
    assert ошибка["code"] == "E_VALIDATION"
    сообщение = str(ошибка["details"])
    assert "company.description" in сообщение
    assert "AIza" not in сообщение, "значение в отказе — это и есть утечка"


@pytest.mark.django_db
def test_загрузка_поверх_чужого_черновика_даёт_409_а_не_400(world, make_client):
    """Найдено ревью: импорт у действующей организации был невозможен вовсе.

    Черновик есть почти всегда, а номер правки запрос принять не умел — совет
    из сообщения («укажите номер правки») был невыполним. Теперь номер
    принимается, а отказ без него — конфликт состояния, а не ошибка файла.
    """
    админ = make_client(world.a.admin)
    with organization_scope(str(world.a.org.id)):
        services.publish(hk.profile(), catalog=adapters)
        services.save_draft(hk.profile())

    документ = админ.get("/api/profile/export").json()
    ответ = админ.post("/api/profile/import", документ, format="json")

    assert ответ.status_code == 409, ответ.content[:200]
    assert error_of(ответ)["code"] == "E_CONFLICT"


@pytest.mark.django_db
def test_загрузка_с_номером_правки_заменяет_черновик(world, make_client):
    """Номер правки — то же согласие, что и в мастере: «я видел вот это»."""
    админ = make_client(world.a.admin)
    with organization_scope(str(world.a.org.id)):
        services.publish(hk.profile(), catalog=adapters)
        черновик = services.save_draft(hk.profile())

    документ = админ.get("/api/profile/export").json()
    документ["expected_revision"] = черновик.revision

    ответ = админ.post("/api/profile/import", документ, format="json")

    assert ответ.status_code == 201, ответ.content[:200]
    assert ответ.json()["revision"] == черновик.revision + 1


@pytest.mark.django_db
def test_имя_файла_несёт_номер_версии(world, make_client):
    """Иначе файлы складываются в «profile (3).json» и путаются между собой."""
    with organization_scope(str(world.a.org.id)):
        версия = services.publish(hk.profile(), catalog=adapters)

    ответ = make_client(world.a.admin).get("/api/profile/export")

    assert f"profile-v{версия.number}.json" in ответ["Content-Disposition"]
    assert ответ["Cache-Control"] == "no-store"


@pytest.mark.django_db
def test_бесконечность_в_документе_не_даёт_внутренней_ошибки(world, make_client):
    """Найдено повторным ревью: `1e999` разбирается в бесконечность.

    Слово `Infinity` перехватывается разбором, а запись числом — нет, и такое
    значение доходило до базы, где кончалось `500`. Администратору при этом
    незачем знать про устройство базы: ему нужен понятный отказ.
    """
    ответ = make_client(world.a.admin).post(
        "/api/profile/import",
        '{"_export": {"schema_version": "1.0"}, "profile": {"x": 1e999}}',
        content_type="application/json",
    )

    assert ответ.status_code == 400, ответ.content[:200]
    assert error_of(ответ)["code"] == "E_VALIDATION"


@pytest.mark.django_db
def test_логическое_значение_номером_правки_не_считается(world, make_client):
    """`true` в JSON — это `1` для `int()`, то есть «правка №1».

    Согласие на замену чужой работы не должно получаться из случайного
    логического значения (найдено повторным ревью).
    """
    ответ = make_client(world.a.admin).post(
        "/api/profile/import",
        {"_export": {"schema_version": "1.0"}, "profile": {}, "expected_revision": True},
        format="json",
    )

    assert ответ.status_code == 400
    assert "expected_revision" in error_of(ответ)["details"]
