"""Посредники уровня запроса.

`TenantContextMiddleware` — единственное место, где организация попадает в контекст.
Точка исполнения инварианта АИ-10: организация берётся из сессии, никогда из тела или
строки запроса.
"""

from __future__ import annotations

from collections.abc import Callable, Iterator

from django.http import HttpRequest, HttpResponse, StreamingHttpResponse

from axon.core.tenancy import organization_scope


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
        with organization_scope(organization_id):
            yield from stream

    def _resolve(self, request: HttpRequest) -> str | None:
        user = getattr(request, "user", None)
        if user is not None and getattr(user, "is_authenticated", False):
            if not user.organization.is_active:
                return None
            return str(user.organization_id)

        client_session = self._resolve_client_session(request)
        if client_session is not None:
            request.client_session = client_session
            return str(client_session.organization_id)

        return None

    def _resolve_client_session(self, request: HttpRequest):
        """Сессия клиента веб-чата по токену из cookie (К-12).

        Подключается вместе с моделью `ClientSession`. До этого момента возвращает
        `None`: подменять это заглушкой, которая «что-нибудь вернёт», нельзя —
        молчаливая подстановка организации и есть тот класс ошибок, против которого
        написан инвариант АИ-10.
        """
        return None
