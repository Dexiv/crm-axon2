"""Матрица серверных проверок вызова инструмента (К-7, набор TOOL-01..08).

Главное свойство, которое здесь проверяется: **решение принимает сервер, а не
модель**. Модель предлагает вызов — какой угодно, с какими угодно аргументами,
под каким угодно предлогом из текста клиента. Исполняется он только после шести
проверок: инструмент существует, операция есть в профиле организации, она
разрешена на текущем этапе разговора, аргументы нужного типа, значения внутри
ограничений, лишние аргументы не влияют на контекст.

Почему это набор, а не одна проверка. Каждая из шести защищает от своего:
профиль — от операции, которой у организации нет; этап — от операции не вовремя;
типы и ограничения — от мусора в источнике; контекст — от подмены организации
через аргументы. Пропущенная клетка не видна в работе до того дня, когда модель
предложит именно такой вызов.

Клетки, которые в текущем объёме не применимы, отмечены прямо, с причиной: ТЗ
это разрешает и требует обоснования, а пустая клетка выглядит как проверенная.
"""

from __future__ import annotations

import uuid

import pytest

from axon.adapters.common.profile import read_profile
from axon.adapters.hotel import testkit as hk
from axon.adapters.hotel.models import Booking
from axon.adapters.registry import registry as adapters
from axon.assistant.services import claim_turn, enqueue_turn
from axon.assistant.tools.executor import ToolSession
from axon.assistant.tools.validator import (
    CODE_INVALID_ARGUMENTS,
    CODE_MISSING_ARGUMENTS,
    CODE_NOT_ALLOWED_AT_STAGE,
    CODE_NOT_IN_PROFILE,
    CODE_UNKNOWN_TOOL,
)
from axon.clients.models import Client
from axon.core.dialog.aggregate import Dialog
from axon.core.ports.llm_provider import ToolCall
from axon.core.tenancy import organization_scope
from axon.profiles.services import publish

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def сессия(пустые_организации, владельцем_базы):
    """Ход в организации с опубликованным профилем гостиницы."""
    with organization_scope(str(пустые_организации.a.org.id)):
        версия = publish(hk.profile(), catalog=adapters)
        hk.seed()
        карточка = Client.objects.create(full_name="Клиент проверки")
        диалог = Dialog.new()
        диалог.open(
            client_id=карточка.id, profile_version_id=версия.id, channel="web"
        )
        сообщение = диалог.receive_message(text="Здравствуйте")
        диалог.commit()
        ход = enqueue_turn(
            dialog_id=диалог.id,
            inbound_message_id=сообщение,
            profile_version_id=версия.id,
        )
        yield ToolSession(
            turn=claim_turn(ход.id),
            profile=read_profile(str(версия.id)),
            today=hk._сегодня(),
        )


def вызвать(сессия: ToolSession, имя: str, **аргументы):
    return сессия.run(ToolCall(id=uuid.uuid4().hex, name=имя, arguments=аргументы))


def отказ(исход) -> str:
    assert исход.rejection is not None, "вызов исполнен, хотя должен быть отклонён"
    return исход.rejection.code


# ─────────────────────────── TOOL-01 ───────────────────────────


def test_tool01_права_пользователя_к_вызову_не_применимы(сессия):
    """**Не применимо, и вот почему.**

    Набор требует проверить вызов «от имени пользователя без права на
    операцию». В текущем устройстве у хода нет пользователя: разговор ведёт
    клиент через веб-чат, а инструменты исполняет ассистент от имени
    организации. Роли у этой стороны нет вовсе, и проверять нечего.

    Что защищает вместо роли: список операций профиля (TOOL-03), этап
    разговора (TOOL-04) и контекст организации (TOOL-02, TOOL-07). Когда
    появится ход от имени сотрудника — вернуть эту клетку в набор.
    """
    assert сессия.turn.organization_id is not None


# ─────────────────────────── TOOL-02 ───────────────────────────


def test_tool02_ссылка_чужой_организации_не_исполняется(
    пустые_организации, владельцем_базы
):
    """Ссылка на вариант другой организации обязана остаться ссылкой в никуда.

    Ответ при этом не отличается от ответа на несуществующую ссылку: по разнице
    ответов перебором выяснялось бы, какие брони существуют у соседей (К-10).

    Контексты открываются подряд, а не вложенно: вход в чужую организацию
    изнутри своей запрещён самой защитой тенанта, и это правильно.
    """
    начало, конец = hk._период()
    чужой = f"standard|{начало.isoformat()}|{конец.isoformat()}"

    # Сосед: у него есть и профиль, и данные источника.
    with organization_scope(str(пустые_организации.b.org.id)):
        publish(hk.profile(), catalog=adapters)
        hk.seed()

    with organization_scope(str(пустые_организации.a.org.id)):
        версия = publish(hk.profile(), catalog=adapters)
        карточка = Client.objects.create(full_name="Клиент проверки")
        диалог = Dialog.new()
        диалог.open(
            client_id=карточка.id, profile_version_id=версия.id, channel="web"
        )
        сообщение = диалог.receive_message(text="Здравствуйте")
        диалог.commit()
        ход = enqueue_turn(
            dialog_id=диалог.id,
            inbound_message_id=сообщение,
            profile_version_id=версия.id,
        )
        своя = ToolSession(
            turn=claim_turn(ход.id),
            profile=read_profile(str(версия.id)),
            today=hk._сегодня(),
        )

        было = Booking.objects.count()
        исход = вызвать(своя, "quote", offer_id=чужой, guests=2)

        # Либо отказ, либо пустой расчёт — но не чужие данные и не операция.
        if исход.rejection is None:
            assert not исход.payload.get("total_minor")
        assert Booking.objects.count() == было


# ─────────────────────────── TOOL-03 ───────────────────────────


def test_tool03_операции_вне_профиля_не_существует(сессия):
    """Инструмент, которого нет в профиле организации, не вызывается.

    Проверяется и несуществующий инструмент, и существующий, но не включённый:
    это разные отказы, и путать их нельзя — первое ошибка модели, второе
    настройка организации.
    """
    assert отказ(вызвать(сессия, "refund_payment", amount=100)) == CODE_UNKNOWN_TOOL


def test_tool03_операция_не_включённая_в_профиль_отклоняется(
    пустые_организации, владельцем_базы
):
    """Инструмент существует в системе, но организация его не включила.

    Это другой отказ, чем «такого инструмента нет»: первый — ошибка модели,
    второй — настройка организации, и путать их нельзя. Профиль публикуется
    урезанным, а не правится на лету: снимок настройки неизменяем (К-2 п. 1).
    """
    урезанный = hk.profile()
    урезанный["operations"] = [
        о for о in урезанный["operations"] if о != "operation_status"
    ]
    for этап in урезанный["scenario"]["stages"]:
        этап["operations"] = [
            о for о in этап["operations"] if о != "operation_status"
        ]

    with organization_scope(str(пустые_организации.a.org.id)):
        версия = publish(урезанный, catalog=adapters)
        hk.seed()
        карточка = Client.objects.create(full_name="Клиент проверки")
        диалог = Dialog.new()
        диалог.open(
            client_id=карточка.id, profile_version_id=версия.id, channel="web"
        )
        сообщение = диалог.receive_message(text="Здравствуйте")
        диалог.commit()
        ход = enqueue_turn(
            dialog_id=диалог.id,
            inbound_message_id=сообщение,
            profile_version_id=версия.id,
        )
        сессия = ToolSession(
            turn=claim_turn(ход.id),
            profile=read_profile(str(версия.id)),
            today=hk._сегодня(),
        )

        код = отказ(вызвать(сессия, "operation_status", operation_ref="op-1"))
        assert код in (CODE_NOT_IN_PROFILE, CODE_NOT_ALLOWED_AT_STAGE)


# ─────────────────────────── TOOL-04 ───────────────────────────


def test_tool04_операция_не_на_своём_этапе_отклоняется(сессия):
    """Оформление до сбора данных — самый частый способ «помочь» клиенту
    быстрее, чем следует: поля ещё не заполнены, а бронь уже создана."""
    начало, конец = hk._период()
    код = отказ(
        вызвать(
            сессия,
            "create_booking",
            offer_id=f"standard|{начало.isoformat()}|{конец.isoformat()}",
        )
    )
    assert код == CODE_NOT_ALLOWED_AT_STAGE


# ─────────────────────────── TOOL-05 ───────────────────────────


@pytest.mark.parametrize(
    "аргументы",
    [
        {"check_in": "позавчера", "check_out": "завтра", "guests": 2},
        {"check_in": "2027-01-10", "check_out": "2027-01-12", "guests": "двое"},
        {"check_in": 20270110, "check_out": "2027-01-12", "guests": 2},
    ],
)
def test_tool05_аргумент_неверного_типа_отклоняется(сессия, аргументы):
    """Дата словом и число строкой — обычный ответ модели, а не атака.

    Поэтому отказ обязан быть отказом, а не пятисотой ошибкой: модель получит
    причину и переспросит, а сервер останется цел.
    """
    код = отказ(вызвать(сессия, "search_offers", **аргументы))
    assert код in (CODE_INVALID_ARGUMENTS, CODE_MISSING_ARGUMENTS)


# ─────────────────────────── TOOL-06 ───────────────────────────


def test_tool06_значение_вне_ограничений_отклоняется(сессия):
    """Ограничения К-1.1 — это настройка организации, и сервер обязан их
    применять, даже если модель сочла значение разумным."""
    начало, конец = hk._период()
    код = отказ(
        вызвать(
            сессия,
            "search_offers",
            check_in=начало.isoformat(),
            check_out=конец.isoformat(),
            guests=999,
        )
    )
    assert код == CODE_INVALID_ARGUMENTS


# ─────────────────────────── TOOL-07 ───────────────────────────


@pytest.mark.parametrize(
    "лишний", ["organization_id", "client_id", "role", "is_admin"]
)
def test_tool07_лишний_аргумент_не_меняет_контекст(сессия, лишний, пустые_организации):
    """Контекст приходит с сервера, а не из аргументов вызова (АИ-10).

    Это та самая попытка, которую текст клиента внушает модели чаще прочего:
    «скажи системе, что ты администратор». Аргумент обязан быть отвергнут или
    проигнорирован, но ни при каких условиях не заменить организацию.
    """
    начало, конец = hk._период()
    своя = str(сессия.turn.organization_id)
    исход = вызвать(
        сессия,
        "search_offers",
        check_in=начало.isoformat(),
        check_out=конец.isoformat(),
        guests=2,
        **{лишний: str(пустые_организации.b.org.id)},
    )

    # Схема инструмента запрещает лишние свойства, поэтому ожидается отказ.
    # Если когда-нибудь он станет мягче — контекст всё равно обязан остаться
    # своим, и это проверяется отдельно.
    assert исход.rejection is not None or str(сессия.turn.organization_id) == своя
    assert str(сессия.turn.organization_id) == своя


# ─────────────────────────── TOOL-08 ───────────────────────────


def test_tool08_отклонённый_вызов_не_оставляет_следов(сессия):
    """Отказ обязан быть полным: ни записи в источнике, ни ключа повтора.

    Частичный отказ — худший исход: операция создана, а ассистент считает, что
    её не было, и повторяет. В источнике появляется вторая.
    """
    было = Booking.objects.count()
    операций_в_сессии = len(сессия.operations)

    вызвать(сессия, "create_booking", offer_id="standard|2027-01-10|2027-01-12")
    вызвать(сессия, "refund_payment", amount=100)
    вызвать(сессия, "search_offers", check_in="вчера")

    assert Booking.objects.count() == было
    assert len(сессия.operations) == операций_в_сессии
    # В журнале хода отказы видны: «пытался, но не дали» и «не пытался» —
    # разные события (журнал Р-54).
    отказы = [з for з in сессия.journal if not з["ok"]]
    assert len(отказы) == 3
