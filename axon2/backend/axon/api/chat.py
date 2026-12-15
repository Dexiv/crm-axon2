"""Веб-чат клиента: сессия, отправка и чтение сообщений, канал (К-12, ADR-0013).

Клиент не регистрируется. Он открывает страницу чата, на которой есть публичный
ключ виджета, и пишет. Первое обращение создаёт карточку клиента, диалог и сессию;
токен сессии уходит в защищённый cookie.

Что здесь важнее состава полей:

* **организация берётся из сессии, никогда из запроса** (АИ-10). Ключ виджета
  участвует только в создании сессии — это единственное место, где организация
  определяется по значению из запроса, и оно же единственное, где иначе нельзя:
  сессии ещё нет. Дальше ключ не читается;
* **ключ виджета не секрет.** Он лишь говорит, к какой организации относится чат.
  Секрет — токен сессии, и он уходит в cookie с признаком `HttpOnly`, поэтому
  скрипты страницы прочитать его не могут: межсайтовый скриптинг не уводит чат;
* **клиент работает только со своим диалогом.** Идентификатор диалога в запросе
  не принимается вовсе — он берётся из сессии. Нечего подменять.
"""

from __future__ import annotations

import logging

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import NotAuthenticated, ValidationError
from rest_framework.response import Response
from rest_framework.renderers import JSONRenderer
from rest_framework.views import APIView

from axon.api.renderers import EventStreamRenderer

from axon.api import channel
from axon.api.views import ByPolicy
# Постановка хода в очередь. Модуль нарочно не знает ни оркестратора, ни
# поставщика модели: путь от обработчика запроса до модели запрещён (АИ-3).
from axon.assistant.services import enqueue_turn
from axon.clients.models import (
    COOKIE_NAME,
    SESSION_LIFETIME,
    Client,
    ClientSession,
    new_token,
    token_hash,
)
from axon.api.cards import MESSAGE_TYPES
from axon.core.dialog.aggregate import MAX_MESSAGE_CHARS, Dialog
from axon.core.events.aggregate import DomainError
from axon.core.events.models import current_version, load as load_events
from axon.core.tenancy import organization_scope, system_scope
from axon.organizations.models import Organization
from axon.profiles import services as profile_services
# Версия профиля для нового диалога. Имя при импорте изменено нарочно: в этом
# модуле уже есть `current_version` журнала событий, и две разные «текущие
# версии» в одном файле — заготовка для подстановки одной вместо другой.
from axon.profiles.services import current_version as current_profile_version

# Имя клиента по умолчанию: настоящее имя он может назвать позже сам или его
# впишет сотрудник. Пустым оставить нельзя — карточка требует непустого имени.
logger = logging.getLogger(__name__)

ANONYMOUS_NAME = "Клиент веб-чата"

#: Предел длины ключа виджета. Совпадает с длиной колонки: более длинное
#: значение не может совпасть ни с одной организацией, и ходить за ним в базу
#: незачем.
WIDGET_KEY_MAX_CHARS = 64


def _text(request) -> str:
    text = (request.data or {}).get("text")
    if not isinstance(text, str) or not text.strip():
        raise ValidationError({"text": "Текст сообщения обязателен"})
    if len(text) > MAX_MESSAGE_CHARS:
        raise ValidationError(
            {"text": f"Сообщение длиннее {MAX_MESSAGE_CHARS} символов"}
        )
    return text


def _session_or_401(request) -> ClientSession:
    """Сессия клиента из cookie. Её устанавливает посредник (АИ-10)."""
    session = getattr(request, "client_session", None)
    if session is None:
        raise NotAuthenticated("Сессия чата не найдена. Откройте чат заново.")
    return session


class ChatSessionView(APIView):
    """Открыть чат: создать карточку клиента, диалог и сессию (К-12 п. 1)."""

    authentication_classes: list = []
    permission_classes = [ByPolicy]

    def post(self, request):
        existing = getattr(request, "client_session", None)
        widget_key = (request.data or {}).get("widget_key")

        # Ключа нет, а сессия есть — перезагрузка страницы. Продолжаем тот же
        # разговор: К-12 п. 4 говорит, что новый диалог появляется при ПОТЕРЕ
        # cookie, а перезагрузка потерей не является. Без этого каждое
        # обновление чата плодило бы карточку клиента, диалог и сессию, а
        # переписка начиналась заново.
        if existing is not None and not widget_key:
            return _продолжить(existing)
        # Тип и длина проверяются до обращения к базе. Список или словарь вместо
        # строки дошли бы до `filter()` и дали пятисотую ошибку вместо отказа с
        # указанием поля: на публичной границе так нельзя (К-7, проверка входа).
        if not isinstance(widget_key, str) or not widget_key.strip():
            raise ValidationError({"widget_key": "Ключ виджета обязателен"})
        if len(widget_key) > WIDGET_KEY_MAX_CHARS:
            raise ValidationError({"widget_key": "Ключ виджета слишком длинный"})

        # Организация ищется вне контекста тенанта: контекста ещё нет, он
        # устанавливается по результату этого поиска. Это и есть то самое
        # единственное место, про которое сказано в описании модуля.
        with system_scope():
            organization = Organization.objects.filter(
                widget_key=widget_key, is_active=True
            ).first()
        if organization is None:
            # Неизвестный или отключённый ключ отвечает одинаково: по разнице
            # ответов перебором выяснялось бы, какие организации существуют.
            raise ValidationError({"widget_key": "Чат недоступен"})

        # Сессия есть, и ключ назвал ТУ ЖЕ организацию — это перезагрузка
        # страницы того же чата. Продолжаем разговор.
        if existing is not None and str(existing.organization_id) == str(organization.id):
            return _продолжить(existing)

        if existing is not None:
            # Сессия есть, но она чужой организации. Так бывает у посетителя,
            # который недавно писал в чат одной компании, а теперь открыл
            # страницу другой: cookie у него общий, браузер один.
            #
            # Продолжить прежний разговор здесь нельзя. Он идёт с другой
            # компанией, и компания, на чьей странице посетитель сейчас, его
            # сообщений не увидит никогда — человек будет писать в пустоту.
            # Поэтому начинается новая сессия, а прежняя остаётся как была:
            # разговор с первой компанией не теряется, просто этот браузер к
            # нему больше не вернётся (журнал Р-39).
            logger.info(
                "Сессия чата организации %s заменена: открыт виджет организации %s",
                existing.organization_id,
                organization.id,
            )

        # Проверка черновика в песочнице (К-2 п. 6, ADR-0025): разговор идёт не
        # по опубликованной версии, а по снимку черновика. Путь при этом тот же,
        # что у клиентов, — отдельного чата для песочницы нет нарочно:
        # проверять надо то, по чему пойдут люди, а не его копию.
        снимок_id = (request.data or {}).get("sandbox_snapshot_id")
        if снимок_id is not None and not isinstance(снимок_id, str):
            raise ValidationError(
                {"sandbox_snapshot_id": "Ожидается идентификатор снимка строкой"}
            )

        token = new_token()
        with organization_scope(str(organization.id)):
            if снимок_id:
                return self._песочница(request, organization, снимок_id, token)
            версия = current_profile_version()
            if версия is None:
                # Диалог закрепляется за версией профиля (К-2 п. 4) и
                # доигрывается по ней (АИ-6). Без опубликованной версии
                # закреплять не за чем: ассистенту неизвестен ни ассортимент, ни
                # валюта, ни сценарий. Открыть чат «пока без профиля» значило бы
                # завести разговор, который потом нельзя ни продолжить, ни
                # воспроизвести.
                #
                # Ответ отличается от ответа на негодный ключ виджета, и это
                # допустимо: ключ виджета публичен — он лежит в коде страницы, —
                # поэтому «ключ есть, но чат не настроен» ничего не раскрывает.
                # Формулировка без внутренней терминологии: «профиль не
                # опубликован» посетителю виджета ничего не объясняет, зато
                # рассказывает об устройстве системы. Владельцу страницы
                # сказанного достаточно, чтобы понять, где искать.
                raise DomainError("Чат этой организации ещё не настроен")
            with transaction.atomic():
                client = Client.objects.create(full_name=ANONYMOUS_NAME)
                dialog = Dialog.new()
                dialog.open(
                    client_id=client.id,
                    profile_version_id=версия.id,
                    channel="web",
                    actor={"kind": "client"},
                )
                dialog.commit()
                session = ClientSession.objects.create(
                    client=client,
                    dialog_id=dialog.id,
                    token_hash=token_hash(token),
                    expires_at=timezone.now() + SESSION_LIFETIME,
                )

        with organization_scope(str(organization.id)):
            имя_организации = _имя_для_клиента()

        ответ = Response(
            {
                "dialog_id": str(session.dialog_id),
                "version": dialog.version,
                # Как организация называется для клиента. Без этого виджет
                # озаглавлен «Чат поддержки» на сайте любой компании, и человек
                # не видит, куда пишет (найдено показом 16.12.2026).
                "organization_name": имя_организации,
            },
            status=201,
        )
        ответ.set_cookie(
            COOKIE_NAME,
            token,
            max_age=int(SESSION_LIFETIME.total_seconds()),
            httponly=True,
            # На учебном стенде соединение без шифрования, и cookie с признаком
            # Secure браузер бы не отдал. В рабочей сборке признак обязателен.
            secure=not settings.DEBUG,
            samesite="Lax",
        )
        return ответ

    # ─────────────────────── песочница (ADR-0025) ───────────────────────

    def _песочница(self, request, organization, снимок_id: str, token: str):
        """Открыть пробный разговор по снимку черновика.

        Сессия заводится обычная, клиентская: ход ассистента идёт тем же путём,
        каким пойдёт у людей. Отличий ровно два — диалог ссылается на снимок, а
        не на версию, и помечен `is_sandbox`.

        Права здесь не проверяются **ролью**, и это не упущение: маршрут
        открытия чата анонимный по устройству (К-12), роли у посетителя нет
        вовсе. Снимок защищает другое: он существует только в своей организации
        (его создаёт администратор через свой маршрут), а идентификатор снимка
        не угадывается.
        """
        try:
            снимок = profile_services.live_snapshot(снимок_id)
        except profile_services.SandboxUnavailable as отказ:
            raise DomainError(str(отказ)) from отказ

        with transaction.atomic():
            client = Client.objects.create(full_name=ANONYMOUS_NAME)
            dialog = Dialog.new()
            dialog.open(
                client_id=client.id,
                profile_version_id=снимок.id,
                channel="web",
                actor={"kind": "client"},
                is_sandbox=True,
            )
            dialog.commit()
            session = ClientSession.objects.create(
                client=client,
                dialog_id=dialog.id,
                token_hash=token_hash(token),
                expires_at=timezone.now() + SESSION_LIFETIME,
            )

        ответ = Response(
            {
                "dialog_id": str(session.dialog_id),
                "version": dialog.version,
                "sandbox": True,
                "expires_at": снимок.expires_at.isoformat(timespec="seconds"),
            },
            status=201,
        )
        ответ.set_cookie(
            COOKIE_NAME,
            token,
            max_age=int(SESSION_LIFETIME.total_seconds()),
            httponly=True,
            secure=not settings.DEBUG,
            samesite="Lax",
        )
        return ответ


class ChatMessagesView(APIView):
    """Сообщения своего диалога: чтение и отправка."""

    authentication_classes: list = []
    permission_classes = [ByPolicy]

    def get(self, request):
        session = _session_or_401(request)
        after = request.GET.get("after")
        try:
            after_version = max(0, int(after)) if after else 0
        except (TypeError, ValueError):
            raise ValidationError({"after": "Ожидается целое неотрицательное число"})

        записи = load_events(
            Dialog.aggregate_type, session.dialog_id, after_version=after_version
        )
        # Состав полей берётся из таблицы аудитории канала, а не собирается здесь
        # заново: иначе чтение и поток однажды разойдутся в том, что видит клиент,
        # и разойдутся тихо.
        сообщения = []
        for запись in записи:
            if запись.event_type not in MESSAGE_TYPES:
                continue
            данные = channel.for_audience(запись, channel.CLIENT)
            if данные is None:
                continue
            сообщения.append({"version": запись.version, **данные})

        return Response(
            {
                "items": сообщения,
                "version": записи[-1].version if записи else after_version,
            }
        )

    def post(self, request):
        """Принять сообщение клиента и поставить ход ассистента в очередь (К-4).

        Обработчик **не вызывает модель** и не вправе её вызвать: он записывает
        сообщение и ставит задачу. Это критерий 60.7 и инвариант АИ-3, и держится
        он не обещанием, а контрактом зависимостей — от этого модуля до поставщика
        модели нет пути даже косвенного.

        Ответ `202`, а не `201`: сообщение принято, ответ на него будет позже и
        придёт каналом. Номер хода возвращается, чтобы интерфейс мог показать
        индикацию ожидания и связать с ней пришедшее уведомление.
        """
        session = _session_or_401(request)
        text = _text(request)
        dialog = Dialog.load(session.dialog_id)
        message_id = dialog.receive_message(text=text, actor={"kind": "client"})
        dialog.commit()
        session.touch()

        ход = None
        if not dialog.led_by_human:
            # Диалог ведёт сотрудник — ассистент молчит (К-5 п. 3). Ход не
            # ставится вовсе: поставить и отбросить значило бы занять слот
            # очереди ради заведомо отброшенного результата.
            ход = _поставить_ход(session.dialog_id, message_id, dialog)

        return Response(
            {
                "message_id": str(message_id),
                "turn_id": str(ход.id) if ход is not None else None,
                "version": dialog.version,
            },
            status=202,
        )


def _имя_для_клиента() -> str:
    """Как организация называется для клиента (К-1, `meta.name`).

    Вызывается в контексте организации. Берётся из опубликованного профиля, а
    не из записи организации: в профиле лежит название **для клиента**, а в
    записи — внутреннее имя, по которому организацию различают в системе. Это
    разные строки, и показывать посетителю надо первую.

    Пустая строка, если профиль ещё не опубликован: заголовок тогда остаётся
    общим, и это лучше, чем показать клиенту внутреннее имя или пустое место
    вместо названия.
    """
    from axon.profiles.services import current_version as текущая_версия

    версия = текущая_версия()
    if версия is None:
        return ""
    документ = версия.payload or {}
    мета = документ.get("meta") or {}
    компания = документ.get("company") or {}
    return str(мета.get("name") or компания.get("legal_name") or "")


def _продолжить(session: ClientSession) -> Response:
    """Ответ «это тот же разговор»: сессия продлевается, диалог тот же.

    Контекст организации устанавливается здесь, а не посредником: на открытии
    чата посредник его намеренно не ставит — организацию там выбирает ключ
    виджета. Берётся он из самой сессии, то есть из серверной записи, а не из
    запроса (АИ-10).
    """
    with organization_scope(str(session.organization_id)):
        session.touch()
        return Response(
            {
                "dialog_id": str(session.dialog_id),
                "version": current_version(Dialog.aggregate_type, session.dialog_id),
                "organization_name": _имя_для_клиента(),
            }
        )


def _поставить_ход(dialog_id, message_id, dialog: Dialog):
    """Поставить ход ассистента, не отменяя уже принятого сообщения.

    ПОРЯДОК ЗДЕСЬ ВАЖНЕЕ, ЧЕМ КАЖЕТСЯ. Сообщение клиента записывается в диалог
    **до** постановки хода — иначе ход ссылался бы на сообщение, которого ещё
    нет. Значит, к моменту постановки сообщение уже принято, и отвечать на
    запрос ошибкой нельзя: клиент увидит отказ, повторит отправку, и в диалоге
    окажутся две копии одной реплики. Ровно это и случилось на стенде —
    четыре копии подряд (журнал Р-38).

    Поэтому любой сбой постановки здесь гасится: сообщение принято, ответ
    ассистента просто не придёт, а диалог уходит сотруднику — человек видит
    вопрос и отвечает сам. Деградация вместо отказа.

    Чаще всего сюда попадает диалог, закреплённый за версией профиля, которой
    нет: такие диалоги остались от времени, когда версии подставлялись
    заглушкой (Р-27). Ассистент на них работать не может и не должен.
    """
    try:
        return enqueue_turn(
            dialog_id=dialog_id,
            inbound_message_id=message_id,
            profile_version_id=dialog.profile_version_id,
        )
    except Exception:  # noqa: BLE001 — принятое сообщение не отменяется сбоем
        logger.exception(
            "Диалог %s: ход не поставлен, сообщение %s принято без ответа "
            "ассистента", dialog_id, message_id,
        )
        _передать_сотруднику(dialog_id)
        return None


def _передать_сотруднику(dialog_id) -> None:
    """Отдать диалог человеку: ассистент на нём работать не может.

    Повторная передача безвредна — агрегат отсекает её сам, если диалог уже
    передан или уже ведётся сотрудником (К-4 п. 4). Сбой самой передачи тоже
    гасится: она и так аварийный путь, и обрушить на ней ответ клиенту значило
    бы заменить одну неприятность другой.
    """
    try:
        диалог = Dialog.load(dialog_id)
        if диалог.handoff_reason is None and not диалог.led_by_human:
            диалог.handoff(reason_code="missing_data")
            диалог.commit()
    except Exception:  # noqa: BLE001 — аварийный путь не вправе обрушить ответ
        logger.exception("Диалог %s: не удалось передать сотруднику", dialog_id)


class ChatStreamView(APIView):
    """Канал событий своего диалога (ADR-0002)."""

    authentication_classes: list = []
    permission_classes = [ByPolicy]
    # Браузер открывает канал через `EventSource`, а тот шлёт
    # `Accept: text/event-stream`. Без этого отображения подбор по заголовку
    # отвечал `406` ещё до метода — канал не открывался (журнал Р-65).
    # JSON первым: `Accept: */*` обязан получать json, иначе ломается К-10.
    renderer_classes = [JSONRenderer, EventStreamRenderer]

    def get(self, request):
        session = _session_or_401(request)
        return channel.stream(
            request,
            aggregate_type=Dialog.aggregate_type,
            aggregate_id=session.dialog_id,
            audience=channel.CLIENT,
        )
