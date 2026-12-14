"""Песочница: проверка черновика без следов в рабочих данных (К-2 п. 6, ADR-0025).

Что здесь доказывается. Администратор обязан увидеть, как работает его
настройка, **до** публикации — иначе он проверяет её на клиентах: публикует
версию, смотрит, правит, а в промежутке по ней уже идут настоящие разговоры.

И обязан увидеть это, ничего не заняв. Проверка, доходящая до настоящей брони,
означает, что администратор, «просто посмотревший, как отвечает ассистент»,
занял номер в гостинице или место на занятии.
"""

from __future__ import annotations

from datetime import timedelta

import pytest
from django.utils import timezone

from axon.adapters.hotel import testkit as hk
from axon.adapters.registry import registry as adapters
from axon.assistant.models import AssistantTurn
from axon.assistant.orchestrator import conduct
from axon.assistant.services import claim_turn, enqueue_turn
from axon.clients.models import Client
from axon.core.dialog.aggregate import Dialog
from axon.core.ports.domain_adapter import OperationStatusCode
from axon.core.tenancy import organization_scope
from axon.profiles import services
from axon.profiles.models import ProfileVersion, SandboxSnapshot
from axon.profiles.services import SandboxUnavailable


@pytest.fixture
def организация(пустые_организации):
    return пустые_организации.a.org


def _черновик(профиль: dict | None = None):
    return services.save_draft(профиль or hk.profile())


# ─────────────────────────── снимок ───────────────────────────


@pytest.mark.django_db(transaction=True)
def test_снимок_не_создаёт_версию_профиля(организация, владельцем_базы):
    """SB-01. К-2 п. 6: проверка черновика версию не создаёт.

    Создай она версию — и диалоги клиентов начали бы закрепляться за пробной
    настройкой, которую администратор собрал «посмотреть».
    """
    with organization_scope(str(организация.id)):
        _черновик()
        снимок = services.snapshot_draft()

        assert ProfileVersion.objects.count() == 0
        assert SandboxSnapshot.objects.count() == 1
        assert снимок.payload == hk.profile()


@pytest.mark.django_db(transaction=True)
def test_снимок_непубликуемого_черновика_снимается(организация, владельцем_базы):
    """SB-02. Проверять черновик и нужно затем, чтобы увидеть, что получилось, — в том
    числе когда он ещё не годен к публикации.

    Отказ здесь означал бы «сначала доделайте, потом посмотрите», то есть
    отбирал бы у песочницы ровно ту работу, ради которой она есть.
    """
    with organization_scope(str(организация.id)):
        негодный = hk.profile()
        негодный["scenario"]["transitions"] = [
            {"from": "collect", "to": "confirm", "when": {"field_filled": "нет_такого"}}
        ]
        _черновик(негодный)

        снимок = services.snapshot_draft()
        assert снимок.draft_revision >= 1


@pytest.mark.django_db(transaction=True)
def test_без_черновика_проверять_нечего(организация, владельцем_базы):
    """SB-03."""
    with organization_scope(str(организация.id)):
        with pytest.raises(SandboxUnavailable):
            services.snapshot_draft()


@pytest.mark.django_db(transaction=True)
def test_снимок_неизменяем(организация, владельцем_базы):
    """SB-04. Разговор доигрывается по тому снимку, при котором начался (АИ-6).

    Правка снимка означала бы ответ, собранный наполовину по старым правилам,
    наполовину по новым, — и администратор смотрел бы не на свою настройку.
    """
    with organization_scope(str(организация.id)):
        _черновик()
        снимок = services.snapshot_draft()

        снимок.payload = {"meta": {"name": "правка"}}
        with pytest.raises(NotImplementedError):
            снимок.save(update_fields=["payload"])


@pytest.mark.django_db(transaction=True)
def test_просроченный_снимок_не_даёт_начать_разговор(организация, владельцем_базы):
    """SB-05."""
    with organization_scope(str(организация.id)):
        _черновик()
        снимок = services.snapshot_draft(ttl_hours=0)

        with pytest.raises(SandboxUnavailable) as отказ:
            services.live_snapshot(снимок.id)
        assert "срок" in str(отказ.value).lower()


@pytest.mark.django_db(transaction=True)
def test_просроченный_снимок_убирается_сторожем(организация, владельцем_базы):
    """SB-06."""
    with organization_scope(str(организация.id)):
        _черновик()
        services.snapshot_draft(ttl_hours=0)
        живой = services.snapshot_draft(ttl_hours=24)

        удалено = services.purge_expired_snapshots()

        assert удалено == 1
        assert list(SandboxSnapshot.objects.values_list("id", flat=True)) == [живой.id]


@pytest.mark.django_db(transaction=True)
def test_снимок_чужой_организации_неотличим_от_несуществующего(
    пустые_организации, владельцем_базы
):
    """SB-07. АИ-10: администратор другой организации снимка не видит."""
    with organization_scope(str(пустые_организации.a.org.id)):
        _черновик()
        снимок = services.snapshot_draft()

    with organization_scope(str(пустые_организации.b.org.id)):
        with pytest.raises(SandboxUnavailable):
            services.live_snapshot(снимок.id)


# ─────────────────────────── ход в песочнице ───────────────────────────


def _пробный_ход(организация):
    """Открыть пробный разговор по снимку и поставить ход."""
    снимок = services.snapshot_draft()
    hk.seed()
    карточка = Client.objects.create(full_name="Проверка настройки")
    диалог = Dialog.new()
    диалог.open(
        client_id=карточка.id,
        profile_version_id=снимок.id,
        channel="web",
        is_sandbox=True,
    )
    начало = hk._сегодня() + timedelta(days=hk.СДВИГ_ДНЕЙ)
    сообщение = диалог.receive_message(
        text=f"Нужен номер с {начало.isoformat()} на 3 ночи"
    )
    диалог.commit()
    return снимок, диалог, enqueue_turn(
        dialog_id=диалог.id,
        inbound_message_id=сообщение,
        profile_version_id=снимок.id,
    )


@pytest.mark.django_db(transaction=True)
def test_диалог_песочницы_работает_по_снимку(организация, владельцем_базы):
    """SB-08. Ссылка диалога указывает на снимок, и ход по ней идёт обычным путём.

    Это и есть смысл решения: отдельного пути для песочницы нет, поэтому
    проверяется то, по чему пойдут клиенты (ADR-0025).
    """
    with organization_scope(str(организация.id)):
        _черновик()
        снимок, диалог, ход = _пробный_ход(организация)

        исход = conduct(claim_turn(ход.id))

        assert исход.state == AssistantTurn.State.DONE
        assert Dialog.load(диалог.id).is_sandbox is True


@pytest.mark.django_db(transaction=True)
def test_изменяющая_операция_в_песочнице_не_доходит_до_адаптера(
    организация, владельцем_базы
):
    """SB-09. Главное обещание песочницы: ни одной настоящей брони.

    Проверяется счётчиком записей источника, а не доверием к коду: запись в
    таблице адаптера означала бы занятый номер, а его занял администратор,
    просто посмотревший, как отвечает ассистент.
    """
    from axon.adapters.hotel.models import Booking
    from axon.assistant.tools.executor import ToolSession
    from axon.core.ports.llm_provider import ToolCall

    with organization_scope(str(организация.id)):
        _черновик()
        снимок, диалог, ход = _пробный_ход(организация)
        было = Booking.objects.count()

        from axon.adapters.common.profile import read_profile

        начало, конец = hk._период()
        сессия = ToolSession(
            turn=claim_turn(ход.id),
            profile=read_profile(str(снимок.id)),
            today=hk._сегодня(),
            sandbox=True,
        )
        # Разговор идёт по этапам, и проверка идёт так же. Сперва сбор данных:
        # на этом этапе разрешён поиск, а оформление ассистенту ещё не
        # предложено (К-7). Песочница прав не добавляет.
        #
        # Поиск идёт по настоящему каталогу: чтение безопасно, а проверять
        # настройку на выдуманных ценах бессмысленно.
        поиск = сессия.run(
            ToolCall(
                id="1",
                name="search_offers",
                arguments={
                    "check_in": начало.isoformat(),
                    "check_out": конец.isoformat(),
                    "guests": 2,
                },
            )
        )
        варианты = поиск.payload.get("offers") or []
        assert варианты, "поиск в песочнице обязан работать по настоящему каталогу"

        # Клиент назвал даты — разговор перешёл на этап оформления, и теперь
        # разрешена изменяющая операция. Вот её-то песочница и обязана не
        # пропустить до источника.
        сессия.field_values.update(
            {
                "check_in": начало.isoformat(),
                "check_out": конец.isoformat(),
                "guests": 2,
            }
        )
        исход = сессия.run(
            ToolCall(
                id="2",
                name="create_booking",
                arguments={"offer_id": варианты[0]["offer_id"]},
            )
        )

        assert Booking.objects.count() == было, "песочница создала настоящую бронь"
        assert исход.payload["status"] == str(OperationStatusCode.OK)
        assert исход.payload["operation_ref"].startswith("sandbox:")
        assert сессия.operations[-1].payload["simulated"] is True


@pytest.mark.django_db(transaction=True)
def test_повтор_операции_в_песочнице_даёт_тот_же_ответ(организация, владельцем_базы):
    """SB-10. К-8 и в песочнице: иначе проверка показывает не то поведение, что в работе."""
    from axon.adapters.common.profile import read_profile
    from axon.assistant.tools.executor import ToolSession
    from axon.core.ports.llm_provider import ToolCall

    with organization_scope(str(организация.id)):
        _черновик()
        снимок, диалог, ход = _пробный_ход(организация)
        начало, конец = hk._период()
        сессия = ToolSession(
            turn=claim_turn(ход.id),
            profile=read_profile(str(снимок.id)),
            today=hk._сегодня(),
            sandbox=True,
            field_values={
                "check_in": начало.isoformat(),
                "check_out": конец.isoformat(),
                "guests": 2,
            },
        )
        аргументы = {"offer_id": f"standard|{начало.isoformat()}|{конец.isoformat()}"}
        первый = сессия.run(ToolCall(id="1", name="create_booking", arguments=аргументы))
        второй = сессия.run(ToolCall(id="2", name="create_booking", arguments=аргументы))

        assert первый.payload["operation_ref"] == второй.payload["operation_ref"]
