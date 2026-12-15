"""Карточки заявки и диалога, список сообщений (ТЗ 3.1.2, К-10, ADR-0021).

Отличие от списков: там объект не называется, здесь он называется в адресе. Это
меняет всё, потому что идентификатор в адресе — единственное, что в запросе может
указать на чужие данные. Поэтому главное в этом модуле не состав полей, а порядок
проверок.

ПОРЯДОК ПРОВЕРОК, и почему он именно такой (К-10, ADR-0021):

1. сессия — нет её, `401`;
2. **объект** — не нашёлся в организации сессии, `404`;
3. **роль** — не положено по роли, `403`;
4. метод — не поддержан, `405`.

Шаги 2 и 3 нельзя поменять местами. Если роль проверять раньше, клиент организации A,
запросив объект организации B, получил бы `403` «не положено по роли» — и узнал бы, что
объект существует. Для несуществующего объекта ответ был бы другим. Разница в ответах и
есть утечка: по ней перебором выясняется, какие идентификаторы заняты.

По той же причине `405` выдаётся только после шага 2. Сам по себе `405` ничего не
раскрывает — он одинаков для чужого и выдуманного объекта. Но он стоял бы *раньше*
поиска, и в тот день, когда у карточки появится запись, порядок проверок придётся
восстанавливать заново, уже под работающим кодом. Дешевле заложить его сразу.

Чужой объект и выдуманный обязаны давать не только одинаковый код, но и одинаковое
тело ответа: формулировка «заявка не найдена» против «объект не найден» — та же утечка,
только через текст.
"""

from __future__ import annotations

import uuid
from typing import Any, ClassVar

from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.renderers import JSONRenderer
from rest_framework.views import APIView

from axon.api.renderers import EventStreamRenderer

from axon.api import channel, policy
from axon.core.dialog.aggregate import Dialog
from axon.core.events.aggregate import Aggregate
from axon.core.events.models import EventLog, current_version, load
from axon.core.request.aggregate import TRANSITIONS, Request, Status
from axon.projections.models import RequestListItem

# Сообщения среди событий диалога.
MESSAGE_TYPES = ("message.received", "message.sent")

MESSAGES_LIMIT_DEFAULT = 50
MESSAGES_LIMIT_MAX = 200


def _moment(value) -> str | None:
    return value.isoformat() if value else None


class AggregateCardView(APIView):
    """Основа карточки агрегата. Держит порядок проверок в одном месте."""

    # Роль здесь не проверяется: она проверяется шагом 3, после поиска объекта.
    # Поставить сюда IsStaff значило бы отдать клиенту 403 на чужой объект.
    permission_classes = [IsAuthenticated]

    aggregate_class: ClassVar[type[Aggregate]]

    def _check_order(self, found: bool) -> None:
        """Шаги 2 и 3: сначала тенант, затем роль.

        Роль спрашивается у таблицы политик по имени маршрута (RBAC-00), а не
        задаётся здесь: иначе права карточек нельзя было бы сверить с матрицей
        ТЗ, не читая этот файл.
        """
        if not found:
            # Без подробностей: текст одинаков для чужого и несуществующего.
            raise NotFound()
        match = self.request.resolver_match
        policy.require(getattr(match, "url_name", None), self.request.user)

    def _load(self, aggregate_id: uuid.UUID) -> tuple[Any, list[EventLog]]:
        """Агрегат и его события, если он есть в организации сессии."""
        aggregate, events = self.aggregate_class.load_with_events(aggregate_id)
        self._check_order(aggregate.exists)
        return aggregate, events

    def _require_found(self, aggregate_id: uuid.UUID) -> None:
        """То же, но без свёртки: когда состояние агрегата не нужно.

        Одна выборка номера последней версии вместо чтения всех событий.
        """
        found = current_version(self.aggregate_class.aggregate_type, aggregate_id) > 0
        self._check_order(found)

    def http_method_not_allowed(self, request, *args, **kwargs):
        # Шаг 4 после шага 2: см. пояснение в описании модуля.
        self._require_found(kwargs["aggregate_id"])
        return super().http_method_not_allowed(request, *args, **kwargs)


class RequestCardView(AggregateCardView):
    """Карточка заявки вместе с историей переходов статуса (ТЗ 3.1.2).

    История не хранится отдельной таблицей — это выборка событий заявки. Поэтому
    рассогласование между статусом и его историей невозможно: источник один.
    """

    aggregate_class = Request

    def get(self, request, aggregate_id: uuid.UUID):
        заявка, события = self._load(aggregate_id)
        return Response(
            {
                "aggregate_id": str(заявка.id),
                "number": self._number(aggregate_id),
                "status": заявка.status,
                "dialog_id": заявка.dialog_id,
                "profile_version_id": заявка.profile_version_id,
                "assignee_id": заявка.assignee_id,
                "fields": заявка.fields,
                # Зафиксированные успешной операцией поля ассистент не меняет
                # (ADR-0014). Фронтенду это нужно, чтобы показать их только для
                # чтения, а не получать отказ после отправки формы.
                "locked_fields": sorted(заявка.locked_fields),
                "version": заявка.version,
                # Разрешённые переходы считает сервер и присылает готовым
                # списком. Повторять таблицу переходов во фронтенде нельзя: две
                # копии правил расходятся, и расходятся тихо — интерфейс
                # предложит переход, которого нет, или спрячет существующий.
                # Запрет при этом всё равно за сервером: это подсказка, а не
                # защита.
                "available_transitions": list(TRANSITIONS[заявка.status]),
                "created_at": _moment(события[0].occurred_at),
                "updated_at": _moment(события[-1].occurred_at),
                "history": self._history(события),
            }
        )

    @staticmethod
    def _number(aggregate_id: uuid.UUID) -> int | None:
        """Номер заявки берётся из проекции: его присваивает она, а не агрегат.

        Выборка идёт через менеджер, то есть уже с фильтром по организации. Чужой
        номер сюда попасть не может, даже если идентификатор агрегата совпал.
        """
        return (
            RequestListItem.objects.filter(aggregate_id=aggregate_id)
            .values_list("number", flat=True)
            .first()
        )

    @staticmethod
    def _history(события: list[EventLog]) -> list[dict[str, Any]]:
        return [
            {
                "from": e.payload.get("from"),
                "to": e.payload.get("to"),
                "at": _moment(e.occurred_at),
                "actor": e.actor,
                "version": e.version,
            }
            for e in события
            if e.event_type == "request.status_changed"
        ]


class DialogCardView(AggregateCardView):
    """Карточка диалога: кто ведёт, в каком состоянии, сколько сообщений."""

    aggregate_class = Dialog

    def get(self, request, aggregate_id: uuid.UUID):
        диалог, события = self._load(aggregate_id)
        return Response(
            {
                "aggregate_id": str(диалог.id),
                "client_id": диалог.client_id,
                "profile_version_id": диалог.profile_version_id,
                "channel": диалог.channel,
                "assigned_to_human": диалог.assigned_to_human,
                "handoff_reason": диалог.handoff_reason,
                "closed": диалог.closed,
                "message_count": диалог.message_count,
                "version": диалог.version,
                # Заявки, рождённые этим разговором. Нужны, чтобы сотрудник мог
                # перейти от переписки к тому, что из неё вышло: связь в данных
                # была всегда (`dialog_id` в заявке), а на экране её не было, и
                # путь «чат → заявка» приходилось искать вручную.
                #
                # Заявок может быть несколько: ключ идемпотентности включает
                # номер хода, поэтому разные ходы одного разговора создают
                # разные заявки.
                "requests": self._заявки_диалога(aggregate_id),
                "created_at": _moment(события[0].occurred_at),
                "updated_at": _moment(события[-1].occurred_at),
            }
        )

    @staticmethod
    def _заявки_диалога(dialog_id: uuid.UUID) -> list[dict]:
        """Заявки этого разговора — из проекции, а не из событий.

        Проекция знает номер заявки, а агрегат нет: номер присваивает она.
        Сотруднику нужен именно номер — по нему заявку называют в разговоре с
        клиентом.
        """
        from axon.projections.models import RequestListItem

        записи = RequestListItem.objects.filter(dialog_id=dialog_id).order_by(
            "created_at"
        )
        return [
            {
                "aggregate_id": str(з.aggregate_id),
                "number": з.number,
                "status": з.status,
            }
            for з in записи
        ]


class DialogMessagesView(AggregateCardView):
    """Сообщения диалога по возрастанию версии.

    Постранично по номеру версии, а не смещением: номер события в агрегате —
    это и есть ключ, которым канал реального времени догоняет пропущенное
    (ADR-0002, `Last-Event-ID`). Один ключ на оба способа чтения означает, что
    переход с опроса на поток не меняет ни порядок, ни границы страниц.

    На странице может оказаться меньше сообщений, чем `limit`: нумерация общая
    на все события агрегата, а сообщения — их часть. Поэтому `next_after`
    считается по последнему прочитанному событию, а не по последнему сообщению.
    """

    aggregate_class = Dialog

    def get(self, request, aggregate_id: uuid.UUID):
        after = self._positive("after", 0)
        limit = self._positive("limit", MESSAGES_LIMIT_DEFAULT)
        if limit > MESSAGES_LIMIT_MAX:
            limit = MESSAGES_LIMIT_MAX

        # Поиск объекта отдельной выборкой: при `after` больше нуля пустая
        # страница — это законный конец диалога, а не его отсутствие, и отличить
        # одно от другого иначе нельзя.
        self._require_found(aggregate_id)

        события = load(
            Dialog.aggregate_type, aggregate_id, after_version=after, limit=limit
        )
        return Response(
            {
                "items": [self._message(e) for e in события if e.event_type in MESSAGE_TYPES],
                "next_after": события[-1].version if len(события) == limit else None,
            }
        )

    def _positive(self, name: str, default: int) -> int:
        """Целое неотрицательное из строки запроса, иначе `400` с указанием поля."""
        raw = self.request.query_params.get(name)
        if raw is None or raw == "":
            return default
        try:
            value = int(raw)
        except (TypeError, ValueError):
            value = -1
        if value < 0:
            raise ValidationError({name: "Ожидается целое неотрицательное число"})
        return value

    @staticmethod
    def _message(event: EventLog) -> dict[str, Any]:
        payload = event.payload
        return {
            "message_id": payload.get("message_id"),
            "version": event.version,
            # У ответа автор записан в событии, у принятого сообщения его роль
            # известна из того, кто действовал.
            "author": payload.get("author") or (event.actor or {}).get("kind") or "client",
            "text": payload.get("text"),
            "at": _moment(event.occurred_at),
        }


class DialogTakeoverView(AggregateCardView):
    """Перехват диалога сотрудником (К-5).

    Отдельный маршрут, а не признак в карточке: перехват — это действие со
    своими правилами, а не правка поля. После него ассистент молчит (К-5 п. 3).
    """

    aggregate_class = Dialog

    def post(self, request, aggregate_id: uuid.UUID):
        диалог, _ = self._load(aggregate_id)
        диалог.take_over(user_id=str(request.user.id))
        диалог.commit()
        return Response({"assigned_to_human": диалог.assigned_to_human,
                         "version": диалог.version})


class DialogStaffMessageView(AggregateCardView):
    """Отправка сообщения сотрудником в диалог, который он ведёт."""

    aggregate_class = Dialog

    def post(self, request, aggregate_id: uuid.UUID):
        диалог, _ = self._load(aggregate_id)
        текст = (request.data or {}).get("text")
        if not isinstance(текст, str) or not текст.strip():
            raise ValidationError({"text": "Текст сообщения обязателен"})
        message_id = диалог.send_staff_message(text=текст, user_id=str(request.user.id))
        диалог.commit()
        return Response(
            {"message_id": str(message_id), "version": диалог.version}, status=201
        )


class DialogStreamView(AggregateCardView):
    """Канал событий диалога для рабочего места (ADR-0002)."""

    aggregate_class = Dialog
    # См. пояснение в `ChatStreamView`: без отображения потока браузер получает
    # `406` и лента рабочего места не обновляется (журнал Р-65).
    renderer_classes = [JSONRenderer, EventStreamRenderer]

    def get(self, request, aggregate_id: uuid.UUID):
        # Проверка до создания потока: внутри тела отказ превратился бы в обрыв
        # соединения вместо внятного кода, а порядок «тенант, затем роль» надо
        # соблюсти так же, как на карточке.
        self._require_found(aggregate_id)
        return channel.stream(
            request,
            aggregate_type=Dialog.aggregate_type,
            aggregate_id=aggregate_id,
            audience=channel.STAFF,
        )


class DialogReleaseView(AggregateCardView):
    """Вернуть диалог ассистенту (К-5).

    Обратное действие к перехвату. Вернуть может только тот сотрудник, который
    диалог ведёт: иначе любой другой снимал бы коллегу с разговора, а человек,
    уже написавший клиенту, об этом бы не узнал. Проверку делает агрегат.
    """

    aggregate_class = Dialog

    def post(self, request, aggregate_id: uuid.UUID):
        диалог, _ = self._load(aggregate_id)
        диалог.release(user_id=str(request.user.id))
        диалог.commit()
        return Response(
            {"assigned_to_human": диалог.assigned_to_human, "version": диалог.version}
        )


class RequestStatusView(AggregateCardView):
    """Смена статуса заявки (ТЗ 3.1.2).

    История переходов не ведётся отдельно: событие смены статуса и есть
    запись истории. Поэтому рассогласование между статусом и его историей
    невозможно — их нечему рассогласовать.

    Правила переходов проверяет агрегат, а не этот обработчик. Интерфейс
    показывает только разрешённые переходы, но полагаться на это нельзя:
    запрос отправляется и мимо интерфейса.
    """

    aggregate_class = Request

    def post(self, request, aggregate_id: uuid.UUID):
        заявка, _ = self._load(aggregate_id)
        куда = (request.data or {}).get("to")
        if куда not in Status.ALL:
            raise ValidationError(
                {"to": f"Допустимые значения: {', '.join(Status.ALL)}"}
            )
        заявка.change_status(
            to=куда, actor={"kind": "staff", "user_id": str(request.user.id)}
        )
        заявка.commit()
        return Response({"status": заявка.status, "version": заявка.version})
