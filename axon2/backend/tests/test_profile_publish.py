"""Черновик, публикация и откат (задачи R3-60-01…04, критерии 60.1–60.3).

Три вещи проверяются особенно внимательно, потому что ломаются незаметно:

* **порядок классов проверки.** К-2 п. 5 требует останавливаться на первом
  непройденном классе. Без остановки документ без половины разделов дал бы
  двадцать «битых ссылок» — двадцать следствий одной причины, и чинить стали бы
  следствия;
* **откат не переписывает историю.** Версия K остаётся как была, появляется
  новая с её содержанием. Равенство контрольных сумм — признак того, что откат
  прошёл правильно, и проверяется он здесь;
* **номер версии не дублируется.** Между чтением максимума и вставкой есть
  окно; тест с одновременными публикациями проверяет, что окна нет.
"""

from __future__ import annotations

import threading

import pytest
from django.db import connections, transaction

from axon.core.profile.publishable import P1, P2, P3, P4, P5, check_publishable
from axon.core.tenancy import organization_scope
from axon.profiles.models import ProfileDraft, ProfileVersion
from axon.profiles.services import (
    DraftConflict,
    NotPublishable,
    VersionNotFound,
    current_draft,
    current_version,
    publish,
    rollback_to,
    save_draft,
)
from tests.test_profile_schema import минимальный

pytestmark = pytest.mark.django_db


class Каталог:
    """Реестр адаптеров для тестов: знает ровно то, что в него положили."""

    def __init__(self, адаптеры: dict[tuple[str, str], set[str]] | None = None) -> None:
        self.адаптеры = адаптеры if адаптеры is not None else {
            ("hotel", "1.0"): {"search_offers", "quote", "create_booking", "operation_status"}
        }

    def is_available(self, name: str, version: str) -> bool:
        return (name, version) in self.адаптеры

    def capabilities(self, name: str, version: str) -> frozenset[str]:
        return frozenset(self.адаптеры.get((name, version), set()))


def годный() -> dict:
    """Документ, который обязан публиковаться: всё на месте и согласовано."""
    документ = минимальный()
    документ["services"] = [
        {"code": "std_room", "title": "Стандартный номер", "unit": "night"}
    ]
    документ["scenario"]["stages"][1]["operations"] = ["search_offers"]
    документ["operations"] = ["search_offers"]
    return документ


# ─────────────────────────── черновик ───────────────────────────


def test_невалидный_черновик_сохраняется(пустые_организации):
    """ТЗ 3.1.3: мастер идёт по шагам, отказ на третьем шаге потерял бы введённое."""
    with organization_scope(пустые_организации.a.org.id):
        черновик = save_draft({"meta": {"name": "Только имя"}})
        assert черновик.revision == 1
        assert current_draft().payload == {"meta": {"name": "Только имя"}}


def test_невалидный_черновик_не_публикуется(пустые_организации):
    with organization_scope(пустые_организации.a.org.id):
        with pytest.raises(NotPublishable) as отказ:
            publish({"meta": {"name": "Только имя"}}, catalog=Каталог())
        assert отказ.value.code == "E_PROFILE_NOT_PUBLISHABLE"
        assert ProfileVersion.objects.count() == 0


def test_возврат_на_предыдущий_шаг_восстанавливает_введённое(пустые_организации):
    """Критерий R3-60-01: возврат на шаг 4 из 6 не теряет данные."""
    with organization_scope(пустые_организации.a.org.id):
        шаг1 = save_draft({"meta": {"name": "Гостиница"}})
        шаг2 = save_draft(
            {"meta": {"name": "Гостиница"}, "company": {"legal_name": "ОсОО"}},
            expected_revision=шаг1.revision,
        )
        прочитано = current_draft().payload
        assert прочитано["meta"]["name"] == "Гостиница"
        assert прочитано["company"]["legal_name"] == "ОсОО"
        assert шаг2.revision == 2


def test_второе_одновременное_сохранение_отклоняется(пустые_организации):
    """Два открытых окна мастера правят один черновик."""
    with organization_scope(пустые_организации.a.org.id):
        черновик = save_draft({"шаг": 1})
        # Оба окна прочитали правку 1.
        save_draft({"шаг": 2}, expected_revision=черновик.revision)
        with pytest.raises(DraftConflict):
            save_draft({"шаг": 3}, expected_revision=черновик.revision)
        assert current_draft().payload == {"шаг": 2}


def test_правка_вслепую_отклоняется(пустые_организации):
    """Запись без указания прочитанной правки затёрла бы чужую работу."""
    with организация_а(пустые_организации):
        save_draft({"шаг": 1})
        with pytest.raises(DraftConflict):
            save_draft({"шаг": 2})


def организация_а(пустые_организации):
    return organization_scope(пустые_организации.a.org.id)


# ─────────────────────── классы запрета публикации ───────────────────────


def test_p1_схема(пустые_организации):
    нарушения = check_publishable({"schema_version": "1.0"}, Каталог())
    assert нарушения and all(н.klass == P1 for н in нарушения)


def test_p2_нет_услуг(пустые_организации):
    документ = годный()
    документ["services"] = []
    нарушения = check_publishable(документ, Каталог())
    assert [н.klass for н in нарушения] == [P2]
    assert нарушения[0].path == "services"


def test_p2_прайс_лист_пуст_при_расчёте_по_списку(пустые_организации):
    документ = годный()
    документ["pricing"] = {"mode": "list", "fallback_price_list": []}
    нарушения = check_publishable(документ, Каталог())
    assert [н.path for н in нарушения] == ["pricing.fallback_price_list"]


def test_p3_условие_ссылается_на_несуществующее_поле(пустые_организации):
    документ = годный()
    документ["scenario"]["transitions"][0]["when"] = {
        "all_required_filled": ["check_in", "unknown_field"]
    }
    нарушения = check_publishable(документ, Каталог())
    assert [н.klass for н in нарушения] == [P3]
    assert нарушения[0].path == "scenario.transitions[0].when.all_required_filled[1]"


def test_p3_переход_в_несуществующий_этап(пустые_организации):
    документ = годный()
    документ["scenario"]["transitions"][0]["to"] = "nowhere"
    нарушения = check_publishable(документ, Каталог())
    assert нарушения[0].path == "scenario.transitions[0].to"


def test_p3_дубль_кода_поля(пустые_организации):
    документ = годный()
    документ["fields"].append(dict(документ["fields"][0]))
    нарушения = check_publishable(документ, Каталог())
    assert нарушения[0].klass == P3
    assert "дважды" in нарушения[0].message


def test_p3_цена_для_несуществующей_услуги(пустые_организации):
    документ = годный()
    документ["pricing"] = {
        "mode": "list",
        "fallback_price_list": [
            {"service_code": "нет_такой", "amount_minor": 1000, "currency": "KGS"}
        ],
    }
    нарушения = check_publishable(документ, Каталог())
    assert нарушения[0].path == "pricing.fallback_price_list[0].service_code"


def test_p4_операция_этапа_не_объявлена_в_профиле(пустые_организации):
    документ = годный()
    документ["scenario"]["stages"][1]["operations"] = ["quote"]
    нарушения = check_publishable(документ, Каталог())
    assert [н.klass for н in нарушения] == [P4]
    assert нарушения[0].path == "scenario.stages[1].operations[0]"


def test_p4_адаптер_не_умеет_заявленную_операцию(пустые_организации):
    документ = годный()
    каталог = Каталог({("hotel", "1.0"): {"quote"}})
    нарушения = check_publishable(документ, каталог)
    assert [н.klass for н in нарушения] == [P4]
    assert "не заявляет" in нарушения[0].message


def test_p5_адаптер_не_зарегистрирован(пустые_организации):
    нарушения = check_publishable(годный(), Каталог({}))
    assert [н.klass for н in нарушения] == [P5]
    assert нарушения[0].path == "adapter.version"


def test_проверка_останавливается_на_первом_классе(пустые_организации):
    """Документ, плохой сразу по нескольким классам, даёт только первый.

    Иначе человек получил бы список следствий одной причины.
    """
    документ = годный()
    документ["services"] = []                       # P2
    документ["scenario"]["transitions"][0]["to"] = "nowhere"   # P3
    нарушения = check_publishable(документ, Каталог({}))      # и P5
    assert {н.klass for н in нарушения} == {P2}


def test_годный_документ_публикуем(пустые_организации):
    assert check_publishable(годный(), Каталог()) == []


# ─────────────────────────── публикация ───────────────────────────


def test_публикация_создаёт_первую_версию(пустые_организации):
    with организация_а(пустые_организации):
        версия = publish(годный(), catalog=Каталог(), user=пустые_организации.a.staff)
        assert версия.number == 1
        assert версия.status == "published"
        assert версия.published_at is not None
        assert len(версия.checksum) == 64


def test_контрольная_сумма_совпадает_с_независимо_посчитанной(пустые_организации):
    from axon.core.profile.canonical import checksum

    with организация_а(пустые_организации):
        версия = publish(годный(), catalog=Каталог())
        assert версия.checksum == checksum(версия.payload)


def test_прежняя_версия_уходит_в_архив(пустые_организации):
    with организация_а(пустые_организации):
        первая = publish(годный(), catalog=Каталог())
        вторая = publish(годный(), catalog=Каталог())
        первая.refresh_from_db()
        assert первая.status == "archived"
        assert вторая.status == "published"
        assert вторая.number == 2
        assert current_version().number == 2


def test_номера_версий_независимы_в_организациях(пустые_организации):
    with организация_а(пустые_организации):
        publish(годный(), catalog=Каталог())
    with organization_scope(пустые_организации.b.org.id):
        версия = publish(годный(), catalog=Каталог())
        assert версия.number == 1, "нумерация утекла между организациями"


def test_отказ_публикации_не_оставляет_следов(пустые_организации):
    документ = годный()
    документ["services"] = []
    with организация_а(пустые_организации):
        with pytest.raises(NotPublishable):
            publish(документ, catalog=Каталог())
        assert ProfileVersion.objects.count() == 0


def test_отказ_несёт_указатель_на_поле(пустые_организации):
    """К-10 и ADR-0019: интерфейс подсвечивает место, а не весь документ."""
    документ = годный()
    документ["scenario"]["transitions"][0]["to"] = "nowhere"
    with организация_а(пустые_организации):
        with pytest.raises(NotPublishable) as отказ:
            publish(документ, catalog=Каталог())
        assert отказ.value.field == "/scenario.transitions[0].to"
        assert len(отказ.value.violations) >= 1


# ─────────────────────────── откат ───────────────────────────


def test_откат_создаёт_новую_версию_с_прежним_содержанием(пустые_организации):
    """К-2 п. 3: история не переписывается, номер растёт."""
    первый = годный()
    второй = годный()
    второй["meta"]["name"] = "Гостиница после правки"

    with организация_а(пустые_организации):
        в1 = publish(первый, catalog=Каталог())
        в2 = publish(второй, catalog=Каталог())
        в3 = rollback_to(1, catalog=Каталог(), user=пустые_организации.a.staff)

        assert в3.number == 3
        # Равенство сумм — штатный признак правильного отката.
        assert в3.checksum == в1.checksum
        assert в3.checksum != в2.checksum
        assert в3.note == "откат к версии 1"

        # Старые версии не изменились.
        в1.refresh_from_db()
        в2.refresh_from_db()
        assert в1.number == 1 and в2.number == 2
        assert в2.status == "archived"
        assert current_version().number == 3


def test_откат_к_несуществующей_версии_отклоняется(пустые_организации):
    with организация_а(пустые_организации):
        publish(годный(), catalog=Каталог())
        with pytest.raises(VersionNotFound):
            rollback_to(99, catalog=Каталог())


def test_откат_перепроверяет_версию(пустые_организации):
    """Адаптер мог исчезнуть: тогда нужен отказ с причиной, а не тихая порча."""
    with организация_а(пустые_организации):
        publish(годный(), catalog=Каталог())
        with pytest.raises(NotPublishable) as отказ:
            rollback_to(1, catalog=Каталог({}))
        assert отказ.value.violations[0].klass == P5


def test_откат_к_чужой_версии_не_находит_её(пустые_организации):
    with organization_scope(пустые_организации.b.org.id):
        publish(годный(), catalog=Каталог())
    with организация_а(пустые_организации):
        with pytest.raises(VersionNotFound):
            rollback_to(1, catalog=Каталог())


# ─────────────────────── одновременная публикация ───────────────────────


@pytest.mark.django_db(transaction=True)
def test_одновременные_публикации_не_дают_дублей_номера(владельцем_базы, пустые_организации):
    """Критерий R3-60-03: между чтением максимума и вставкой есть окно.

    Поток проверяет именно то, что блокировка строки организации его закрывает.
    Прогон идёт на настоящих транзакциях, поэтому помечен `transaction=True`.
    """
    сколько = 5
    ошибки: list[BaseException] = []
    барьер = threading.Barrier(сколько)

    def публикует() -> None:
        try:
            барьер.wait(timeout=10)
            with organization_scope(пустые_организации.a.org.id):
                publish(годный(), catalog=Каталог())
        except BaseException as сбой:  # noqa: BLE001 — переносим в главный поток
            ошибки.append(сбой)
        finally:
            connections.close_all()

    потоки = [threading.Thread(target=публикует) for _ in range(сколько)]
    for поток in потоки:
        поток.start()
    for поток in потоки:
        поток.join(timeout=30)

    assert not ошибки, f"публикация упала: {ошибки[:2]}"

    with organization_scope(пустые_организации.a.org.id):
        номера = sorted(
            ProfileVersion.objects.values_list("number", flat=True)
        )
    assert номера == list(range(1, сколько + 1)), f"номера с пропусками или дублями: {номера}"
