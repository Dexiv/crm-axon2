"""Ссылки между объектами: проверяется ли принадлежность у каждой ссылки при записи.

R08 раздел 6.2: «принадлежность проверяется у каждой ссылки при записи, не только у
корневого объекта» (ISO-06, RBAC-09); К-7: сервер проверяет принадлежность тенанту.
tenancy.py обещает защиту составными внешними ключами `(organization_id, ...)`; в
миграциях их нет, а ссылочные колонки проекций (`dialog_id`, `client_id`,
`assignee_id`, `assigned_to_human`) это голые UUID без внешних ключей.

Тесты работают на уровне агрегатов: API записи пока нет, это единственная доступная
точка, через которую сервисный слой будет писать.
"""

from __future__ import annotations

import uuid

import pytest
from django.db import transaction

from axon.core.dialog.aggregate import Dialog
from axon.core.request.aggregate import Request
from axon.core.tenancy import organization_scope
from axon.projections.models import DialogListItem, RequestListItem
from tests.conftest import rows_in_db

pytestmark = pytest.mark.django_db


def заявка_с_чужим_диалогом(w):
    r = Request.new()
    r.create(dialog_id=w.b.dialog_id, profile_version_id=w.a.profile_version_id, fields={})
    r.commit()


def назначить_чужого_сотрудника(w):
    r = Request.load(w.a.request_id)
    r.assign(user_id=str(w.b.staff.id))
    r.commit()


def перехват_чужим_сотрудником(w):
    d = Dialog.load(w.a.dialog_id)
    d.take_over(user_id=str(w.b.staff.id))
    d.commit()


def диалог_с_чужой_карточкой_клиента(w):
    d = Dialog.new()
    d.open(client_id=w.b.client_card_id, profile_version_id=w.a.profile_version_id, channel="web")
    d.commit()


def заявка_с_чужой_версией_профиля(w):
    r = Request.new()
    r.create(dialog_id=w.a.dialog_id, profile_version_id=w.b.profile_version_id, fields={})
    r.commit()


ОПЕРАЦИИ = {
    "заявка_ссылается_на_чужой_диалог": заявка_с_чужим_диалогом,
    "ответственный_из_чужой_организации": назначить_чужого_сотрудника,
    "перехват_диалога_чужим_сотрудником": перехват_чужим_сотрудником,
    "диалог_с_чужой_карточкой_клиента": диалог_с_чужой_карточкой_клиента,
    "заявка_с_чужой_версией_профиля": заявка_с_чужой_версией_профиля,
}


# Непроверяемых ссылок больше нет: все пять проверяются, и все пять тестов обязаны
# быть зелёными. Словарь оставлен пустым нарочно — он и механизм строгой пометки
# ниже нужны следующей ссылке, которая появится раньше своей модели.
#
# Как это работало и почему сработало. Две ссылки — на карточку клиента и на версию
# профиля — сверять было не с чем, пока не было самих моделей: идентификатор
# несуществующей сущности ни в одной организации ни на что не указывает, и «чужой»
# от «выдуманного» неотличим в принципе. Проверки были помечены строгим xfail, то
# есть прогон краснел бы, начни они проходить. Обязательство так не терялось — в
# отличие от красного теста, который со временем перестают замечать.
#
# Снято: карточка клиента — 09.12.2026 вместе с сессией веб-чата (К-12); версия
# профиля — 13.12.2026 вместе с движком профилей и реестром адаптеров, без которых
# ни одной опубликованной версии не существовало (класс запрета P5). Журнал
# расхождений, пункт Р-24.
НЕПРОВЕРЯЕМЫЕ: dict[str, str] = {}


def _параметр(название: str):
    причина = НЕПРОВЕРЯЕМЫЕ.get(название)
    if причина is None:
        return название
    return pytest.param(
        название,
        marks=pytest.mark.xfail(
            strict=True,
            reason=f"{причина}: ссылку не с чем сверять, обязательство Р-24",
        ),
    )


@pytest.mark.parametrize("название", [_параметр(н) for н in sorted(ОПЕРАЦИИ)])
def test_iso_r01_ссылка_на_объект_чужой_организации_отвергается_при_записи(world, название):
    принято = False
    with organization_scope(world.a.org.id):
        try:
            with transaction.atomic():
                ОПЕРАЦИИ[название](world)
            принято = True
        except Exception:  # noqa: BLE001 — любой отказ приемлем
            принято = False
    if принято:
        строки_a = [
            (r.dialog_id, r.assignee_id, r.profile_version_id)
            for r in rows_in_db(RequestListItem, organization_id=world.a.org.id)
        ] + [
            (d.client_id, d.assigned_to_human, d.profile_version_id)
            for d in rows_in_db(DialogListItem, organization_id=world.a.org.id)
        ]
        чужие = {
            world.b.dialog_id, world.b.staff.id, world.b.client_card_id,
            world.b.profile_version_id,
        }
        попали = [
            ref for row in строки_a for ref in row if ref is not None and uuid.UUID(str(ref)) in чужие
        ]
        pytest.fail(
            f"{название}: запись принята, в строках организации A теперь "
            f"идентификаторы организации B: {попали[:2]}"
        )
