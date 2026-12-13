"""Инструменты модели: разрешения, проверка аргументов, исполнение (К-7).

Модель не получает доступа к адаптеру. Она может лишь **попросить** вызвать
инструмент, а исполнять или нет — решает сервер. Здесь проверяется это решение.

Почему проверка не формальность: модель — недоверенный источник. Её уговаривает
текст клиента, она ошибается в разборе и предлагает то, чего профиль не
позволяет. Описания инструментов — подсказка, а не преграда; преграда здесь.
"""

from __future__ import annotations

import uuid

import pytest

from axon.adapters.common.profile import read_profile
from axon.adapters.hotel import testkit as hotel_testkit
from axon.adapters.hotel.models import Booking
from axon.adapters.registry import registry as adapters
from axon.assistant.models import AssistantTurn
from axon.assistant.orchestrator import conduct
from axon.assistant.services import claim_turn, enqueue_turn
from axon.assistant.tools import specs
from axon.assistant.tools.executor import MAX_CALLS, ToolSession
from axon.assistant.tools.validator import (
    CODE_INVALID_ARGUMENTS,
    CODE_MISSING_ARGUMENTS,
    CODE_NOT_ALLOWED_AT_STAGE,
    CODE_NOT_IN_PROFILE,
    CODE_UNKNOWN_TOOL,
)
from axon.core.dialog.aggregate import Dialog
from axon.core.events.models import load as load_events
from axon.core.ports.llm_provider import ToolCall
from axon.core.tenancy import organization_scope
from axon.profiles.services import publish
from axon.providers.fake.provider import FakePlan, FakeProvider, FakeStep

pytestmark = pytest.mark.django_db

УСЛУГА = hotel_testkit.С_ОСТАТКАМИ


@pytest.fixture
def стенд(world):
    """Организация с профилем гостиницы, наполненным источником и ходом."""
    from datetime import date, timedelta

    with organization_scope(str(world.a.org.id)):
        версия = publish(hotel_testkit.profile(), catalog=adapters)
        hotel_testkit.seed()

        диалог = Dialog.new()
        диалог.open(
            client_id=world.a.client_card_id,
            profile_version_id=версия.id,
            channel="web",
        )
        сообщение = диалог.receive_message(text="Нужен номер на двоих")
        диалог.commit()
        ход = enqueue_turn(
            dialog_id=диалог.id,
            inbound_message_id=сообщение,
            profile_version_id=версия.id,
        )
        начало = hotel_testkit._сегодня() + timedelta(days=hotel_testkit.СДВИГ_ДНЕЙ)
    return Стенд(
        world=world,
        ход=ход,
        версия=версия,
        заезд=начало,
        выезд=начало + timedelta(days=hotel_testkit.НОЧЕЙ),
    )


class Стенд:
    def __init__(self, world, ход, версия, заезд, выезд):
        self.world = world
        self.ход = ход
        self.версия = версия
        self.заезд = заезд
        self.выезд = выезд

    def сессия(self) -> ToolSession:
        from datetime import date

        return ToolSession(
            turn=self.ход,
            profile=read_profile(str(self.версия.id)),
            today=self.заезд - __import__("datetime").timedelta(days=10),
        )

    @property
    def значения(self) -> dict:
        return {
            "check_in": self.заезд.isoformat(),
            "check_out": self.выезд.isoformat(),
            "guests": 2,
        }

    def вызов(self, имя: str, **аргументы) -> ToolCall:
        return ToolCall(id=f"{имя}#1", name=имя, arguments=аргументы)


def заглушка(*шаги: FakeStep) -> FakeProvider:
    return FakeProvider(FakePlan(steps=шаги), sleep=lambda _: None)


# ─────────────────────────── что предлагается модели ───────────────────────────


def test_на_первом_этапе_оформления_не_предлагают(world, стенд):
    """Этап задаёт не только порядок вопросов, но и набор инструментов (К-7)."""
    with organization_scope(str(world.a.org.id)):
        сессия = стенд.сессия()
        assert сессия.stage == "collect"
        имена = {и.name for и in сессия.tools()}

        assert {"search_offers", "quote"} <= имена
        assert "create_booking" not in имена, "оформление предложено до сбора данных"
        # Записать заявку и позвать человека можно всегда: профиль, запрещающий
        # это, сделал бы ассистента бесполезным и опасным соответственно.
        assert {"create_request", "update_request", "handoff"} <= имена


def test_аргументы_инструментов_описаны_полями_профиля(world, стенд):
    with organization_scope(str(world.a.org.id)):
        сессия = стенд.сессия()
        поиск = next(и for и in сессия.tools() if и.name == "search_offers")

        свойства = поиск.parameters["properties"]
        assert {"check_in", "check_out", "guests"} <= set(свойства)
        assert свойства["guests"]["type"] == "number"
        # Чужого поля в схеме нет и быть не может: набор полей — настройка
        # организации.
        assert поиск.parameters["additionalProperties"] is False


# ─────────────────────────── пять видов отказа (К-7) ───────────────────────────


def test_несуществующий_инструмент(world, стенд):
    with organization_scope(str(world.a.org.id)):
        исход = стенд.сессия().run(стенд.вызов("выдать_скидку", сумма=100))
        assert исход.rejection.code == CODE_UNKNOWN_TOOL
        assert исход.payload["error"] == CODE_UNKNOWN_TOOL


def test_операция_не_разрешена_на_этапе(world, стенд):
    """`create_booking` есть в профиле, но этап разговора ещё не тот."""
    with organization_scope(str(world.a.org.id)):
        исход = стенд.сессия().run(стенд.вызов("create_booking", offer_id="x|y|z"))
        assert исход.rejection.code == CODE_NOT_ALLOWED_AT_STAGE


def test_операции_нет_в_профиле():
    """Проверка стоит, хотя опубликованный профиль до неё не доводит.

    Класс запрета P4 не выпускает в публикацию профиль, где этап называет
    операцию, которой нет в `operations`. То есть через настоящий профиль эта
    ветка недостижима — и проверяется она напрямую, как преграда второго ряда.

    Зачем она тогда нужна. Список разрешённых операций приходит в исполнитель
    параметром, и путей вызова со временем станет больше одного: песочница,
    раннер прогонов, импорт. Проверка, опирающаяся только на то, что «профиль
    же проверен при публикации», однажды окажется без этой опоры.
    """
    from datetime import date

    from axon.assistant.tools.validator import validate_call

    отказ = validate_call(
        ToolCall(id="1", name="search_offers", arguments={}),
        fields=[],
        profile_operations=(),          # профиль операции не объявлял
        stage_operations=("search_offers",),  # а этап называет
        today=date(2027, 1, 1),
    )
    assert отказ is not None and отказ.code == CODE_NOT_IN_PROFILE


def test_негодное_значение_поля_не_доходит_до_адаптера(world, стенд):
    """«30 февраля» и «гостей 9999» останавливаются здесь, а не у адаптера."""
    with organization_scope(str(world.a.org.id)):
        сессия = стенд.сессия()
        исход = сессия.run(
            стенд.вызов("search_offers", check_in="30 февраля", guests=2)
        )
        assert исход.rejection.code == CODE_INVALID_ARGUMENTS
        assert исход.rejection.field == "check_in"
        assert сессия.offers == [], "вызов исполнился, хотя не прошёл проверку"


def test_нет_обязательного_аргумента(world, стенд):
    with organization_scope(str(world.a.org.id)):
        исход = стенд.сессия().run(стенд.вызов("quote"))
        assert исход.rejection.code == CODE_MISSING_ARGUMENTS
        assert исход.rejection.field == "offer_id"


def test_выдуманная_причина_передачи_отвергается(world, стенд):
    """Перечень причин закрытый (К-4.2): выдуманная ничего не объяснит."""
    with organization_scope(str(world.a.org.id)):
        исход = стенд.сессия().run(стенд.вызов("handoff", reason_code="надоело"))
        assert исход.rejection.code == CODE_INVALID_ARGUMENTS


def test_предел_вызовов_на_ход(world, стенд):
    """Модель, зациклившаяся на подборе, израсходовала бы срок хода."""
    with organization_scope(str(world.a.org.id)):
        сессия = стенд.сессия()
        for _ in range(MAX_CALLS):
            сессия.run(стенд.вызов("search_offers", **стенд.значения))
        последний = сессия.run(стенд.вызов("search_offers", **стенд.значения))
        assert последний.rejection.code == "too_many_calls"


# ─────────────────────────── исполнение ───────────────────────────


def test_подбор_и_расчёт_накапливают_факты(world, стенд):
    """Факты хода собираются из того, что вычислили инструменты (К-6)."""
    with organization_scope(str(world.a.org.id)):
        сессия = стенд.сессия()

        поиск = сессия.run(стенд.вызов("search_offers", **стенд.значения))
        assert поиск.payload["count"] >= 1
        ссылка = поиск.payload["offers"][0]["offer_id"]

        расчёт = сессия.run(стенд.вызов("quote", offer_id=ссылка))
        assert расчёт.payload["availability_confirmed"] is False
        # Сумма отдаётся и числом, и готовой строкой: складывать и
        # форматировать деньги модель не должна.
        assert расчёт.payload["total_text"].endswith("KGS")
        assert расчёт.payload["total_minor"] > 0

        контекст = сессия.turn_context()
        assert len(контекст["offers"]) >= 1 and len(контекст["quotes"]) == 1


def test_запись_заявки_открывает_следующий_этап(world, стенд):
    """Этап считается заново после каждого вызова: записанное значение может
    открыть оформление прямо внутри хода."""
    with organization_scope(str(world.a.org.id)):
        сессия = стенд.сессия()
        assert сессия.stage == "collect"

        исход = сессия.run(стенд.вызов("create_request", values=стенд.значения))

        assert исход.payload["request_id"]
        assert сессия.stage == "confirm", "этап не пересчитан после записи заявки"
        assert "create_booking" in {и.name for и in сессия.tools()}


def test_повторная_запись_заявки_в_одном_ходе_не_создаёт_вторую(world, стенд):
    """Идентификатор заявки выведен из хода (К-8): второй раз получится тот же."""
    from axon.projections.models import RequestListItem

    with organization_scope(str(world.a.org.id)):
        было = RequestListItem.objects.count()
        сессия = стенд.сессия()
        первая = сессия.run(стенд.вызов("create_request", values=стенд.значения))
        вторая = сессия.run(
            стенд.вызов("create_request", values={"guests": 3})
        )

        assert вторая.payload["request_id"] == первая.payload["request_id"]
        assert RequestListItem.objects.count() == было + 1
        # Второй вызов стал исправлением: значение обновлено, а не продублировано.
        assert сессия.field_values["guests"] == 3


def test_оформление_идёт_ключом_хода_и_не_двоится(world, стенд):
    """Повтор того же вызова в том же ходе даёт тот же ключ (К-8)."""
    with organization_scope(str(world.a.org.id)):
        сессия = стенд.сессия()
        # Порядок важен и сам по себе: подбор разрешён на этапе сбора, а
        # оформление — только после того, как данные записаны. Поменяй их
        # местами, и подбор получит отказ «не разрешено на этапе».
        поиск = сессия.run(стенд.вызов("search_offers", **стенд.значения))
        ссылка = поиск.payload["offers"][0]["offer_id"]
        сессия.run(стенд.вызов("create_request", values=стенд.значения))

        первый = сессия.run(
            стенд.вызов("create_booking", offer_id=ссылка, **стенд.значения)
        )
        второй = сессия.run(
            стенд.вызов("create_booking", offer_id=ссылка, **стенд.значения)
        )

        assert первый.payload["status"] == "ok", первый.payload
        assert первый.payload["operation_ref"] == второй.payload["operation_ref"]
        assert Booking.objects.count() == 1


def test_неизвестный_исход_подсказывает_спросить_статус(world, стенд, monkeypatch):
    """ТЗ 3.2.3: после `unknown` повторять операцию нельзя."""
    from axon.core.ports.domain_adapter import OperationResult, OperationStatusCode

    with organization_scope(str(world.a.org.id)):
        сессия = стенд.сессия()
        сессия.run(стенд.вызов("create_request", values=стенд.значения))

        class Неопределённый:
            name, version = "hotel", "1.0"

            def create_booking(self, params, ctx):
                return OperationResult(
                    status=OperationStatusCode.UNKNOWN,
                    operation_ref="hotel:abc",
                    idempotency_key=ctx.idempotency_key or "",
                )

        monkeypatch.setattr(сессия, "_адаптер", lambda: Неопределённый())
        исход = сессия.run(стенд.вызов("create_booking", offer_id="std_room|a|b"))

        assert исход.payload["status"] == "unknown"
        assert "спроси статус" in исход.payload["next"]


# ─────────────────────────── ход целиком ───────────────────────────


def test_ход_с_инструментами_доводит_ответ_до_клиента(world, стенд):
    """Сквозной путь: модель просит подбор, получает факты, отвечает текстом.

    Круг с инструментами не считается попыткой исправления: ассистент не
    ошибся, он собирает сведения.
    """
    with organization_scope(str(world.a.org.id)):
        провайдер = заглушка(
            FakeStep(
                tool_calls=(
                    ToolCall(
                        id="t1",
                        name="search_offers",
                        arguments=стенд.значения,
                    ),
                )
            ),
            FakeStep(text="Подобрал варианты, уточните пожелания."),
        )

        исход = conduct(claim_turn(стенд.ход.id), provider=провайдер)

        assert исход.state == AssistantTurn.State.DONE
        события = [
            з.event_type for з in load_events(Dialog.aggregate_type, стенд.ход.dialog_id)
        ]
        assert "message.sent" in события
        стенд.ход.refresh_from_db()
        assert стенд.ход.attempts == 0, "круг с инструментами засчитан как исправление"


def test_инструмент_передачи_завершает_ход_эскалацией(world, стенд):
    """Клиент попросил человека — ассистент обязан уметь его позвать."""
    with organization_scope(str(world.a.org.id)):
        провайдер = заглушка(
            FakeStep(
                tool_calls=(
                    ToolCall(
                        id="t1", name="handoff",
                        arguments={"reason_code": "client_request"},
                    ),
                )
            )
        )

        исход = conduct(claim_turn(стенд.ход.id), provider=провайдер)

        assert исход.handoff_reason == "client_request"
        события = [
            з.event_type for з in load_events(Dialog.aggregate_type, стенд.ход.dialog_id)
        ]
        assert "dialog.handoff" in события
        assert "message.sent" not in события
