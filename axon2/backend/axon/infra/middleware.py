"""Посредники уровня запроса.

`TenantContextMiddleware` — единственное место, где организация попадает в контекст.
Точка исполнения инварианта АИ-10: организация берётся из сессии, никогда из тела или
строки запроса.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator

from django.http import (
    HttpRequest,
    HttpResponse,
    JsonResponse,
    StreamingHttpResponse,
)

from axon.api import errors
from axon.clients.models import COOKIE_NAME, ClientSession, token_hash
from axon.core.tenancy import organization_scope, system_scope

# Поверхность веб-чата (К-12). Адреса перечислены здесь, а не выводятся из
# схемы адресов: посредник обязан принять решение об организации до того,
# как запрос дойдёт до представления, и разбирать схему ради этого дороже
# и запутаннее, чем назвать префикс.
CHAT_PATH_PREFIX = "/api/chat/"

# Единственный адрес чата, на котором организация определяется НЕ сессией, а
# публичным ключом виджета из тела запроса. Сессия здесь тоже читается — она
# нужна представлению, чтобы отличить перезагрузку страницы от открытия чата
# другой компании, — но контекст организации по ней не устанавливается.
#
# Иначе получается так: у посетителя остался cookie чата одной компании, он
# открывает страницу другой, и контекст приходит от первой. Представление тогда
# не может даже разыменовать ключ второй — выборка организаций внутри чужого
# контекста сузится до чужой организации, а выход в системную область изнутри
# контекста запрещён, и запрещён правильно (журнал Р-39).
CHAT_SESSION_PATH = "/api/chat/session"


class TenantContextMiddleware:
    """Устанавливает организацию текущего запроса.

    Источников ровно два, и оба серверные:

    * сессия сотрудника или администратора — организация из учётной записи;
    * сессия клиента веб-чата (К-12, ADR-0013) — из записи сессии по токену в
      защищённом cookie.

    Ничего из запроса — ни `org_id` в теле, ни параметр строки, ни заголовок — на выбор
    организации не влияет. Попытка прочитать их вне этого пакета ловится линтером АИ-10.

    Если организация не определена, контекст не устанавливается, и любая выборка
    тенантных данных упадёт с `TenantContextMissing` — громко, вместо тихой отдачи
    чужих данных.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        user = getattr(request, "user", None)
        if (
            user is not None
            and getattr(user, "is_authenticated", False)
            and not user.organization.is_active
        ):
            # Организация отключена. Отказываем здесь и явно: без контекста
            # организации любая выборка упала бы с `TenantContextMissing`, то есть
            # пользователь получал бы 500 и писал в журнал ошибку на каждый запрос.
            # Отключённая организация — это штатное состояние, а не сбой.
            return JsonResponse(
                errors.build("E_FORBIDDEN", "Доступ организации приостановлен"),
                status=403,
            )

        organization_id = self._resolve(request)
        if organization_id is None:
            return self.get_response(request)

        with organization_scope(organization_id):
            response = self.get_response(request)

        # Потоковый ответ (канал событий по ADR-0002) формируется лениво: его тело
        # выполняется уже после выхода из контекста. Поэтому оборачиваем сам поток,
        # иначе первая же выборка внутри генератора упадёт без контекста организации.
        if isinstance(response, StreamingHttpResponse):
            response.streaming_content = self._scoped_stream(
                organization_id, response.streaming_content
            )
        return response

    @staticmethod
    def _scoped_stream(organization_id: str, stream) -> Iterator[bytes]:
        """Обернуть поток так, чтобы организация жила только во время выработки.

        Наивное `with organization_scope(...): yield from stream` держало бы
        организацию выставленной и между элементами: генератор не имеет своего
        контекста, он меняет контекст того, кто его читает. Пока сервер отдаёт
        поток, весь остальной код в этом потоке исполнения работал бы «внутри»
        организации подписчика, а два потока разных организаций, читаемых
        вперемешку, подменяли бы организацию друг другу.

        Поэтому контекст входит и выходит на каждом элементе: он установлен ровно
        на время выработки очередного куска и снят на время его выдачи.
        """
        iterator = iter(stream)
        while True:
            with organization_scope(organization_id):
                try:
                    chunk = next(iterator)
                except StopIteration:
                    return
            yield chunk

    def _resolve(self, request: HttpRequest) -> str | None:
        """Организация запроса. Две поверхности, два независимых источника.

        Веб-чат (К-12) — отдельная поверхность со своей сессией. Её организацию
        задаёт токен из cookie, и учётная запись сотрудника на неё не влияет
        вообще.

        Разделение не формальность. Без него чат и рабочее место не уживаются в
        одном браузере: вошедший сотрудник приносит cookie сессии, посредник
        берёт организацию из неё, а обработчик чата получает контекст, которого
        не ждёт. Открыть чат клиента рядом с рабочим местом — это первое, что
        делают при проверке работы, и это обязано работать.

        Обратное тоже верно: cookie чата не должна влиять на рабочее место.
        Поэтому сессия чата читается только на адресах чата.
        """
        if request.path.startswith(CHAT_PATH_PREFIX):
            client_session = self._resolve_client_session(request)
            if client_session is None:
                # Нет сессии чата — нет и организации. Учётная запись сотрудника
                # здесь не подходит: она о другой поверхности.
                return None
            request.client_session = client_session
            if request.path == CHAT_SESSION_PATH:
                # Открытие чата: организацию выбирает ключ виджета, а не прежний
                # cookie. Представление само войдёт в нужный контекст — в тот,
                # который назовёт ключ, либо в контекст продолжаемой сессии.
                return None
            return str(client_session.organization_id)

        # Отключённая организация до сюда не доходит: отказ выдан в `__call__`.
        user = getattr(request, "user", None)
        if user is not None and getattr(user, "is_authenticated", False):
            return str(user.organization_id)

        return None

    def _resolve_client_session(self, request: HttpRequest):
        """Сессия клиента веб-чата по токену из cookie (К-12, ADR-0013).

        Поиск идёт по отпечатку токена, а не по самому токену: в базе хранится
        только отпечаток, поэтому её выписка не даёт войти ни в одну сессию.

        Выборка выполняется вне контекста организации — его как раз предстоит
        установить по найденной сессии. Это не обход изоляции: отпечаток токена
        уникален во всём кластере, и подобрать его нельзя, в нём 256 бит
        случайности. Организация при этом берётся из записи сессии, а не из
        запроса, как того требует АИ-10.
        """
        token = request.COOKIES.get(COOKIE_NAME)
        if not token:
            return None

        with system_scope():
            session = (
                ClientSession.objects.filter(token_hash=token_hash(token))
                .select_related("organization")
                .first()
            )
        if session is None or not session.is_usable:
            # Истёкшая и отозванная сессия ведут себя как отсутствующая: клиент
            # получит отказ и откроет чат заново, создав новый диалог (К-12 п. 4).
            return None
        if not session.organization.is_active:
            return None
        return session
