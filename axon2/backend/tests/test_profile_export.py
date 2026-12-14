"""Экспорт профиля без секретов и импорт с проверкой (К-1.3, критерий 60.4).

Набор EXP-01..08 роли R8 плюс четыре отказа импорта (R3-60-06).

Главная мысль, из-за которой набор написан именно так: **экспорт — это файл,
который человек перешлёт**. Он уйдёт в почту, в мессенджер, в репозиторий
подрядчика; путь файла не контролирует никто. Поэтому проверяется не «мы
старались не выгружать секрет», а «в файле его нет» — по тем же шаблонам, по
которым ищет сканер (раздел 6.6 ТЗ роли R8).

Канарейки здесь не для красоты: это строки, которых в файле быть не может ни
при каком стечении обстоятельств. Найдётся метка — значит путь утечки есть, и
неважно, через какое поле он прошёл.
"""

from __future__ import annotations

import json

import pytest

from axon.adapters.hotel import testkit as hk
from axon.adapters.registry import registry as adapters
from axon.core.profile.secrets import scan_secrets
from axon.core.tenancy import organization_scope
from axon.profiles import services
from axon.profiles.models import ProfileDraft
from axon.profiles.services import ExportBlocked, ImportRejected
from tests.conftest import error_of

КАНАРЕЙКА_СЕКРЕТА = "AXON-CANARY-SECRET-1"
КАНАРЕЙКА_PII = "AXON-CANARY-PII-1"

# Чего в этом наборе нет и почему — сказано здесь, а не умолчано: набор,
# выглядящий полным, не будучи им, хуже неполного.
#
# **EXP-04** (экспорт журналов в CSV и JSON без текстов сообщений, ключей и
# инструкции) к выгрузке профиля не относится: это другой экспорт, журналов
# К-9, и он по дорожной карте делается к гейту 90 % ролью R7. Проверять его
# сейчас нечего — выгрузки журналов не существует.
#
# **EXP-05** проверяется частично, и это сказано в самой проверке: хранилища
# секретов на этом гейте ещё нет, поэтому «организация B не прочитала секрет
# организации A» проверить нечем. Проверяется то, что проверяемо.


def _профиль_с_pii() -> dict:
    """Профиль-фикстура, в котором есть поле с персональными данными.

    Канарейка стоит в каждом месте, где поле себя проявляет: в коде, в
    заголовке, в примере и в значении по умолчанию. Удали экспорт поле
    наполовину — метка останется, и тест это покажет.
    """
    профиль = hk.profile()
    профиль["fields"] = [
        *профиль["fields"],
        {
            "code": f"passport_{КАНАРЕЙКА_PII}".lower().replace("-", "_"),
            "title": f"Документ {КАНАРЕЙКА_PII}",
            "type": "text",
            "required": False,
            # Образец тоже под меткой: он описывает форму персональных данных,
            # а значит и сам их выдаёт.
            "constraints": {"max_len": 32, "pattern": f"^{КАНАРЕЙКА_PII}-[0-9]+$"},
            "stage": "collect",
            "pii": True,
        },
    ]
    return профиль


@pytest.fixture
def организация(пустые_организации):
    return пустые_организации.a.org


def _опубликовать(профиль: dict):
    hk.seed()
    return services.publish(профиль, catalog=adapters)


# ─────────────────────────── EXP-01: секреты ───────────────────────────


@pytest.mark.django_db(transaction=True)
def test_exp01_в_экспорт_уходит_только_ссылка_на_секрет(организация, владельцем_базы):
    """EXP-01: значение секрета остаётся на сервере (АИ-2, К-1.3)."""
    with organization_scope(str(организация.id)):
        профиль = hk.profile()
        профиль["adapter"]["config_ref"] = "secret://hotel/pms"
        _опубликовать(профиль)

        документ = services.export_profile()

    текст = json.dumps(документ, ensure_ascii=False)
    assert "secret://hotel/pms" in текст
    assert КАНАРЕЙКА_СЕКРЕТА not in текст
    assert документ["profile"]["adapter"]["config_ref"] == "secret://hotel/pms"


@pytest.mark.django_db(transaction=True)
def test_exp01_exp08_строка_вида_ключа_останавливает_экспорт(
    организация, владельцем_базы
):
    """EXP-01 и EXP-08: находка сканера не чистится молча, а отменяет выгрузку.

    EXP-08 оставляет выбор за R3: либо отклонять сохранение такой строки, либо
    не выгружать её. **Выбран третий путь, и он объясним:** сохранение не
    отклоняется, выгрузка останавливается целиком.

    Почему не отклонять сохранение. Шаблоны ошибаются: «AIza…» может оказаться
    куском настоящего описания, а человек, которому мастер отказал сохранить
    текст без внятной причины, станет обходить мастер, а не исправлять текст.

    Почему не чистить молча. Человек получил бы файл, считал его полным, а в нём
    не хватало бы части профиля — и узнал бы об этом в худший момент, при
    импорте на чужом стенде.

    Остановка говорит правду: «в профиле есть строка, похожая на ключ; уберите
    её». Решение записано в журнал расхождений (Р-50).
    """
    with organization_scope(str(организация.id)):
        профиль = hk.profile()
        профиль["company"]["description"] = f"ключ AIza{'A' * 35}"
        _опубликовать(профиль)

        with pytest.raises(ExportBlocked) as отказ:
            services.export_profile()

    # В сообщении об отказе — путь и имя шаблона, но не само значение: иначе
    # секрет утечёт туда, куда утекают сообщения об ошибках, — в журнал.
    сообщение = str(отказ.value)
    assert "company.description" in сообщение
    assert "AIza" not in сообщение


def test_место_находки_называется_точно_а_не_наугад():
    """Найдено двумя заходами ревью: путь находки был приблизительным.

    Он искался по смещению в тексте всего документа и ошибался на значениях с
    кавычками и переводом строки, а при двух одинаковых значениях называл путь
    первого. Человеку при этом сообщалось не то поле, которое надо чинить.
    """
    from axon.profiles.services import ExportBlocked, build_export_document

    профиль = hk.profile()
    профиль["meta"]["name"] = 'Гостиница "У озера"\nвторая строка'
    профиль["company"]["description"] = "ключ AIza" + "E" * 35

    with pytest.raises(ExportBlocked) as отказ:
        build_export_document(профиль)

    сообщение = str(отказ.value)
    assert "company.description" in сообщение
    assert "в документе целиком" not in сообщение
    assert "AIza" not in сообщение


def test_разнесённая_пара_имя_и_значение_тоже_находится():
    """Найдено ревью: имя и значение лежат в соседних ключах.

    `{"kind": "password", "value": "Qwertyuiop"}` — в тексте они не рядом, и
    шаблон «имя — значение» такую пару не видит. По отдельности ни «password»,
    ни «Qwertyuiop» находкой не являются, поэтому объект, где имя секрета
    названо значением, проверяется целиком.
    """
    from axon.profiles.services import ExportBlocked, build_export_document

    профиль = hk.profile()
    профиль["company"]["contacts"] = [{"kind": "password", "value": "Qwertyuiop"}]

    with pytest.raises(ExportBlocked) as отказ:
        build_export_document(профиль)

    assert "company.contacts" in str(отказ.value)
    assert "Qwertyuiop" not in str(отказ.value)


def test_обычная_пара_ключ_и_значение_находится():
    """`"password": "qwerty"` в одном ключе: пара собирается из пути."""
    from axon.profiles.services import ExportBlocked, build_export_document

    профиль = hk.profile()
    # Имя секрета стоит значением ключа `kind`, значение — рядом. Пара
    # собирается и из пути, и из соседних ключей, поэтому ловится обоими
    # способами.
    профиль["company"]["contacts"] = [{"kind": "token", "value": "abcdef123456"}]

    with pytest.raises(ExportBlocked):
        build_export_document(профиль)


# ─────────────────────────── EXP-02: поля pii ───────────────────────────


@pytest.mark.django_db(transaction=True)
def test_exp02_поле_с_персональными_данными_не_выгружается_целиком(
    организация, владельцем_базы
):
    """EXP-02: ни кода, ни заголовка, ни примера, ни значения по умолчанию."""
    with organization_scope(str(организация.id)):
        _опубликовать(_профиль_с_pii())
        документ = services.export_profile()

    текст = json.dumps(документ, ensure_ascii=False)
    assert КАНАРЕЙКА_PII not in текст
    коды = [п["code"] for п in документ["profile"]["fields"]]
    assert not any("passport" in к for к in коды)


@pytest.mark.django_db(transaction=True)
def test_exp02_удаление_поля_записывается_в_предупреждения(
    организация, владельцем_базы
):
    """Человек должен знать, что файл неполон, — иначе импорт удивит его."""
    with organization_scope(str(организация.id)):
        _опубликовать(_профиль_с_pii())
        документ = services.export_profile()

    пути = [п["path"] for п in документ["_export"]["warnings"]]
    assert any(п.startswith("fields[") for п in пути)
    # Предупреждение говорит, ЧТО удалено, но не показывает значений.
    assert all(КАНАРЕЙКА_PII not in json.dumps(п, ensure_ascii=False) for п in пути)


# ─────────────── Чистка ссылок на удалённые поля ───────────────
#
# Эти проверки — про единственное место, где выгрузка **меняет смысл** профиля.
# Удалив поле, она обязана что-то сделать с условиями, которые на него
# ссылались, и любой выбор здесь меняет поведение импортированного профиля.
# Поэтому выбор записан правилом (ТЗ роли R3, раздел 6.1), а правило — этими
# проверками.


def _профиль_с_условием(условие: dict, pii_код: str = "secret_doc") -> dict:
    """Профиль, где переход ссылается на поле с персональными данными."""
    профиль = hk.profile()
    профиль["fields"] = [
        *профиль["fields"],
        {
            "code": pii_код,
            "title": "Документ",
            "type": "text",
            "required": False,
            "stage": "collect",
            "pii": True,
        },
    ]
    профиль["scenario"]["transitions"] = [
        *профиль["scenario"]["transitions"],
        {"from": "collect", "to": "confirm", "when": условие},
    ]
    return профиль


def test_код_удалённого_поля_исчезает_из_списка_обязательных():
    """Список перечисляет поля — одного в нём просто не станет.

    Переход при этом остаётся: «заполнены A и B» без B — это «заполнено A»,
    условие того же рода, просто слабее. Удали мы весь переход, профиль потерял
    бы шаг, которого никто не отменял.
    """
    from axon.core.profile.export import build_export

    профиль = _профиль_с_условием(
        {"all_required_filled": ["check_in", "secret_doc"]}
    )
    итог = build_export(профиль)

    последний = итог.profile["scenario"]["transitions"][-1]
    assert последний["when"] == {"all_required_filled": ["check_in"]}
    assert any("all_required_filled" in п.path for п in итог.warnings)


def test_переход_по_заполненности_удалённого_поля_удаляется_целиком():
    """`field_filled` без поля — не условие попроще, а условие без смысла.

    Оставь мы переход без предиката — он стал бы безусловным, и импортированный
    профиль повёл бы себя иначе, чем исходный. Молча.
    """
    from axon.core.profile.export import build_export

    профиль = _профиль_с_условием({"field_filled": "secret_doc"})
    было = len(профиль["scenario"]["transitions"])
    итог = build_export(профиль)

    assert len(итог.profile["scenario"]["transitions"]) == было - 1
    assert any("переход удалён" in п.reason for п in итог.warnings)


def test_пустой_список_обязательных_удаляет_переход():
    """Пустой список означал бы «все обязательные заполнены», то есть истину
    всегда. Это другое условие, а не то же самое."""
    from axon.core.profile.export import build_export

    профиль = _профиль_с_условием({"all_required_filled": ["secret_doc"]})
    было = len(профиль["scenario"]["transitions"])
    итог = build_export(профиль)

    assert len(итог.profile["scenario"]["transitions"]) == было - 1


@pytest.mark.parametrize(
    "условие",
    [
        {"any_of": [{"field_equals": {"field": "secret_doc", "value": "да"}}]},
        {"all_of": [{"field_in": {"field": "secret_doc", "values": ["да"]}}]},
        {"not": {"field_filled": "secret_doc"}},
    ],
)
def test_нечинимая_часть_условия_удаляет_весь_переход(условие):
    """И «и», и «или», и отрицание с выброшенным слагаемым значат не то же самое.

    Выбросить часть «или» — значит сузить условие, часть «и» — расширить, а
    отрицание и вовсе перевернуть. Общего безопасного выбора нет, поэтому выбор
    один: переход удаляется.
    """
    from axon.core.profile.export import build_export

    профиль = _профиль_с_условием(условие)
    было = len(профиль["scenario"]["transitions"])
    итог = build_export(профиль)

    assert len(итог.profile["scenario"]["transitions"]) == было - 1


def test_под_отрицанием_список_не_сужается_а_переход_удаляется():
    """Найдено ревью: под `not` сужение списка переворачивает смысл.

    «Не (заполнены A и B)» истинно, когда не заполнено хотя бы одно из двух.
    Убери B — и условие станет «не заполнено A», то есть перестанет срабатывать
    в случае, когда B пусто, а A заполнено. Для прочих предикатов правило уже
    требует удалять переход; под отрицанием это верно и для списка.
    """
    from axon.core.profile.export import build_export

    профиль = _профиль_с_условием(
        {"not": {"all_required_filled": ["check_in", "secret_doc"]}}
    )
    было = len(профиль["scenario"]["transitions"])
    итог = build_export(профиль)

    assert len(итог.profile["scenario"]["transitions"]) == было - 1
    assert any("переход удалён" in п.reason for п in итог.warnings)


def test_под_отрицанием_внутри_комбинатора_переход_тоже_удаляется():
    """Отрицание не перестаёт быть отрицанием оттого, что лежит внутри «или»."""
    from axon.core.profile.export import build_export

    профиль = _профиль_с_условием(
        {
            "any_of": [
                {"field_filled": "check_in"},
                {"not": {"all_required_filled": ["secret_doc", "check_in"]}},
            ]
        }
    )
    было = len(профиль["scenario"]["transitions"])
    итог = build_export(профиль)

    assert len(итог.profile["scenario"]["transitions"]) == было - 1


def test_негодный_документ_не_обрушивает_выгрузку():
    """Найдено ревью: версию можно опубликовать в обход проверок (так делает
    стенд), и тогда в условии встречается что угодно.

    Выгрузка обязана с этим справиться: падение означает `500` на действии
    администратора, который ничего неправильного не делал — он всего лишь
    попросил файл.
    """
    from axon.core.profile.export import build_export

    профиль = _профиль_с_условием({"field_filled": ["список", "вместо", "строки"]})
    профиль["scenario"]["transitions"].append(
        {"from": "collect", "to": "confirm", "when": {"all_required_filled": [42, None]}}
    )
    # Переход вовсе без условия: ключа `when` нет. Направление необычное
    # нарочно — чтобы отличить его от переходов самой фикстуры.
    профиль["scenario"]["transitions"].append({"from": "confirm", "to": "greet"})

    итог = build_export(профиль)

    # Ключ `when` не появляется там, где его не было: `null` в нём означал бы
    # «условия нет», то есть безусловный переход.
    без_условия = [
        п
        for п in итог.profile["scenario"]["transitions"]
        if п.get("from") == "confirm" and п.get("to") == "greet"
    ]
    assert без_условия, "переход без условия из выгрузки пропал"
    assert all("when" not in п for п in без_условия)


def test_условие_без_удалённых_полей_не_трогается():
    """Выгрузка не чинит того, что не ломала: иначе два экспорта одного
    профиля отличались бы друг от друга."""
    from axon.core.profile.export import build_export

    профиль = _профиль_с_условием({"field_filled": "check_in"})
    итог = build_export(профиль)

    assert итог.profile["scenario"]["transitions"][-1]["when"] == {
        "field_filled": "check_in"
    }


def test_выгрузка_повторяема():
    """Два вызова на одном документе дают один и тот же результат.

    Иначе контрольная сумма в манифесте ничего не значит, а сверить два файла
    между собой нельзя.
    """
    from axon.core.profile.export import build_export

    профиль = _профиль_с_условием({"all_required_filled": ["check_in", "secret_doc"]})
    первый = build_export(профиль)
    второй = build_export(профиль)

    assert первый.profile == второй.profile
    assert [п.as_dict() for п in первый.warnings] == [
        п.as_dict() for п in второй.warnings
    ]


def test_выгрузка_не_меняет_исходный_документ():
    """Документ версии неизменяем (К-2 п. 1), и выгрузка обязана это уважать:
    она работает с копией, а не правит снимок в памяти."""
    from axon.core.profile.export import build_export

    профиль = _профиль_с_условием({"field_filled": "secret_doc"})
    было_полей = len(профиль["fields"])
    было_переходов = len(профиль["scenario"]["transitions"])

    build_export(профиль)

    assert len(профиль["fields"]) == было_полей
    assert len(профиль["scenario"]["transitions"]) == было_переходов


# ─────────────── EXP-03: переписка и прочие данные ───────────────


@pytest.mark.django_db(transaction=True)
def test_exp03_в_экспорте_нет_ни_одного_сообщения(организация, владельцем_базы):
    """EXP-03: экспорт — это настройка, а не данные.

    Проверяется не «мы не добавляли сообщений», а отсутствие ключей, которыми
    переписка могла бы просочиться, если кто-то расширит формат.
    """
    with organization_scope(str(организация.id)):
        _опубликовать(hk.profile())
        документ = services.export_profile()

    текст = json.dumps(документ, ensure_ascii=False)
    assert "message" not in текст.lower()
    assert "dialog" not in текст.lower()
    assert set(документ) == {"_export", "profile"}


# ─────────────── EXP-06: сканер по всему файлу ───────────────


@pytest.mark.django_db(transaction=True)
def test_exp06_сканер_шаблонов_по_готовому_файлу_молчит(организация, владельцем_базы):
    """EXP-06: 0 совпадений по списку шаблонов раздела 6.6."""
    with organization_scope(str(организация.id)):
        _опубликовать(_профиль_с_pii())
        документ = services.export_profile()

    assert scan_secrets(json.dumps(документ, ensure_ascii=False)) == []


# ─────────────── Манифест ───────────────


@pytest.mark.django_db(transaction=True)
def test_манифест_несёт_версию_схемы_и_сумму_выгруженного(
    организация, владельцем_базы
):
    """Сумма считается от того, что в файле, а не от исходной версии.

    Экспорт профиля с полем `pii` отличается от самого профиля, и сумма версии
    к нему уже не относится. Напиши мы в манифест сумму версии — импорт сверял
    бы файл с тем, чего в нём нет.
    """
    from axon.core.profile.canonical import checksum

    with organization_scope(str(организация.id)):
        версия = _опубликовать(_профиль_с_pii())
        документ = services.export_profile()

    assert документ["_export"]["schema_version"] == версия.schema_version
    assert документ["_export"]["checksum"] == checksum(документ["profile"])
    assert документ["_export"]["checksum"] != версия.checksum
    assert документ["_export"]["exported_at"]


# ─────────────── Эвристика энтропии: предупреждение, не отказ ───────────────


@pytest.mark.django_db(transaction=True)
def test_длинная_строка_даёт_предупреждение_но_не_останавливает(
    организация, владельцем_базы
):
    """Раздел 6.6: строка от 32 знаков base64 или hex — предупреждение.

    Остановить ею выгрузку нельзя: под неё попадают и законные вещи — внешний
    идентификатор, длинный код. Но и промолчать нельзя: человек проверит сам.
    """
    with organization_scope(str(организация.id)):
        профиль = hk.profile()
        профиль["company"]["description"] = "Код интеграции " + "a1b2c3d4" * 6
        _опубликовать(профиль)

        документ = services.export_profile()

    причины = [п["reason"] for п in документ["_export"]["warnings"]]
    assert any("похожа на ключ по виду" in п for п in причины)


@pytest.mark.django_db(transaction=True)
def test_контрольная_сумма_сама_себя_не_помечает(организация, владельцем_базы):
    """Сумма в манифесте — ровно такая строка. Предупреждать о собственной
    работе значило бы приучить человека пропускать предупреждения мимо глаз."""
    with organization_scope(str(организация.id)):
        _опубликовать(hk.profile())
        документ = services.export_profile()

    assert документ["_export"]["warnings"] == []


# ─────────────── Импорт: четыре отказа ───────────────


@pytest.mark.django_db(transaction=True)
def test_импорт_отвергает_чужую_версию_схемы(организация, владельцем_базы):
    with organization_scope(str(организация.id)):
        документ = {
            "_export": {"schema_version": "0.9", "checksum": "", "exported_at": ""},
            "profile": hk.profile(),
        }
        with pytest.raises(ImportRejected) as отказ:
            services.import_profile(документ, catalog=adapters)
        assert "schema_version" in str(отказ.value)
        assert ProfileDraft.objects.count() == 0, "отказ не оставляет следов"


@pytest.mark.django_db(transaction=True)
def test_импорт_отвергает_неизвестный_адаптер(организация, владельцем_базы):
    """Профиль без адаптера нужной версии нечем исполнять (К-3, класс P5)."""
    with organization_scope(str(организация.id)):
        профиль = hk.profile()
        профиль["adapter"] = {"name": "nonexistent", "version": "9.9"}
        документ = services.build_export_document(профиль)
        with pytest.raises(ImportRejected):
            services.import_profile(документ, catalog=adapters)
        assert ProfileDraft.objects.count() == 0, "отказ не оставляет следов"


@pytest.mark.django_db(transaction=True)
def test_импорт_отвергает_ссылку_на_несуществующее_поле(организация, владельцем_базы):
    """Класс P3: переход сценария ссылается на поле, которого нет."""
    with organization_scope(str(организация.id)):
        профиль = hk.profile()
        профиль["scenario"]["transitions"][-1]["when"] = {"field_filled": "нет_такого"}
        документ = services.build_export_document(профиль)
        with pytest.raises(ImportRejected):
            services.import_profile(документ, catalog=adapters)
        assert ProfileDraft.objects.count() == 0, "отказ не оставляет следов"


@pytest.mark.django_db(transaction=True)
def test_импорт_отвергает_ссылку_на_несуществующую_операцию(
    организация, владельцем_базы
):
    """Класс P4: этап разрешает операцию, которой нет в списке профиля."""
    with organization_scope(str(организация.id)):
        профиль = hk.profile()
        профиль["scenario"]["stages"][-1]["operations"] = ["нет_такой_операции"]
        документ = services.build_export_document(профиль)
        with pytest.raises(ImportRejected):
            services.import_profile(документ, catalog=adapters)
        assert ProfileDraft.objects.count() == 0, "отказ не оставляет следов"


@pytest.mark.django_db(transaction=True)
def test_импорт_отвергает_файл_с_несовпавшей_суммой(организация, владельцем_базы):
    """Найдено ревью: поле суммы в манифесте никто не сверял.

    Поле, которое никто не проверяет, создаёт ложное чувство целости: человек
    видит контрольную сумму и считает, что файл проверяется.
    """
    with organization_scope(str(организация.id)):
        _опубликовать(hk.profile())
        документ = services.export_profile()
        документ["profile"]["meta"]["name"] = "Правка мимо суммы"

        with pytest.raises(ImportRejected) as отказ:
            services.import_profile(документ, catalog=adapters)
        assert "сумма" in str(отказ.value).lower()


@pytest.mark.django_db(transaction=True)
def test_импорт_отвергает_документ_с_секретом(организация, владельцем_базы):
    """Сканер стоит и на входе: выгрузка чужого стенда могла быть сделана чем
    угодно, и принятый секрет — это секрет, который мы приняли сами (АИ-2)."""
    with organization_scope(str(организация.id)):
        профиль = hk.profile()
        профиль["company"]["description"] = "ключ AIza" + "C" * 35
        # Документ собирается в обход выгрузки: сама выгрузка такой профиль не
        # выпустит (fail-closed), а импорт обязан отказать независимо от того,
        # чем файл сделан.
        документ = {
            "_export": {"schema_version": "1.0", "checksum": "", "exported_at": ""},
            "profile": профиль,
        }
        with pytest.raises(ImportRejected) as отказ:
            services.import_profile(документ, catalog=adapters)
        assert "секрет" in str(отказ.value).lower()
        assert "AIza" not in str(отказ.value)


@pytest.mark.django_db(transaction=True)
def test_пустой_каталог_переданный_явно_не_подменяется_глобальным(
    организация, владельцем_базы
):
    """Найдено ревью: `catalog or default_catalog()` подменял пустой реестр.

    У реестра есть `__len__`, и пустой реестр ложен. Тест, передавший пустой
    каталог нарочно, получал ответ глобального — то есть проверял не то, что
    собирался.
    """
    from axon.core.ports.adapter_catalog import EmptyCatalog

    with organization_scope(str(организация.id)):
        _опубликовать(hk.profile())
        документ = services.export_profile()

        with pytest.raises(ImportRejected):
            services.import_profile(документ, catalog=EmptyCatalog())


# ─────────────── Круг: экспорт → импорт в другую организацию ───────────────


@pytest.mark.django_db(transaction=True)
def test_круг_экспорт_импорт_в_другую_организацию_даёт_черновик(
    пустые_организации, владельцем_базы
):
    """R3-60-06: импорт создаёт **черновик**, а не версию.

    Версию создаёт публикация, и путь к ней один для всех профилей — иначе
    импорт стал бы способом обойти проверки публикации.
    """
    with organization_scope(str(пустые_организации.a.org.id)):
        _опубликовать(hk.profile())
        документ = services.export_profile()

    with organization_scope(str(пустые_организации.b.org.id)):
        черновик = services.import_profile(документ, catalog=adapters)
        assert черновик.payload["meta"]["name"] == документ["profile"]["meta"]["name"]
        assert services.current_version() is None, (
            "импорт не публикует: публикация идёт обычным путём"
        )


@pytest.mark.django_db(transaction=True)
def test_exp05_ссылка_на_секрет_не_даёт_второй_организации_доступа(
    пустые_организации, владельцем_базы
):
    """EXP-05: в файле только ссылка, и принять её вторая организация не может.

    Прежняя редакция проверки заканчивалась на «в черновике нет значений, а
    ссылка осталась ссылкой» и честно оговаривала слабость: хранилища секретов
    на этом гейте нет, поэтому «B не прочитал секрет A» проверить нечем.

    Проверять нечем **разыменование**, но приём — есть чем, и с набором ISO-09
    импорт чужой ссылки отклоняется. Поэтому здесь проверяется пара: значения в
    выгрузке нет (EXP-01 по сути) и ссылка не становится ссылкой организации B.
    """
    with organization_scope(str(пустые_организации.a.org.id)):
        профиль = hk.profile()
        профиль["adapter"]["config_ref"] = "secret://hotel/pms"
        _опубликовать(профиль)
        документ = services.export_profile()

    assert scan_secrets(json.dumps(документ, ensure_ascii=False)) == []

    with organization_scope(str(пустые_организации.b.org.id)):
        with pytest.raises(ImportRejected):
            services.import_profile(документ, catalog=adapters)
        assert ProfileDraft.objects.count() == 0


@pytest.mark.django_db(transaction=True)
def test_выгрузка_по_номеру_не_достаёт_версию_чужой_организации(
    пустые_организации, владельцем_базы
):
    """Номер версии сквозной **внутри организации**, и первая версия есть у обеих.

    Это и делает проверку нужной: запрос «версия 1» в организации, где версий
    нет, обязан ответить отказом, а не чужой версией 1. Ошибка такого рода не
    выглядит ошибкой — она выглядит работающей выгрузкой.
    """
    with organization_scope(str(пустые_организации.a.org.id)):
        _опубликовать(hk.profile())

    with organization_scope(str(пустые_организации.b.org.id)):
        with pytest.raises(services.VersionNotFound):
            services.export_profile(number=1)
