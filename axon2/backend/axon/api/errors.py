"""Единый формат ошибок API (К-10).

Все ошибки наружу выглядят одинаково:

    {"error": {"code": "...", "message": "...", "target": "...", "field": "...",
               "details": {}}}

`message` — всегда на русском языке (ТЗ 3.3.3). `field` — указатель JSON Pointer,
`target` говорит, в каком документе искать (ADR-0019): без него фронтенд не знает,
в какой форме подсвечивать элемент.

Отдельно важное: внутренние подробности наружу не уходят. Трассировка, SQL и пути
попадают в журнал, а клиент получает код и человеческую формулировку (ТЗ 3.3.2).
"""

from __future__ import annotations

import logging

from django.core.exceptions import PermissionDenied, ValidationError as DjangoValidation
from django.http import Http404
from rest_framework import exceptions as drf
from rest_framework.response import Response
from rest_framework.views import exception_handler as drf_handler

from axon.core.events.aggregate import AggregateNotFound, DomainError
from axon.core.events.models import ConcurrencyError, VersionGap
from axon.api.policy import RouteWithoutPolicy
from axon.core.references import UnknownReference
from axon.core.tenancy import TenantContextMissing, TenantMismatch

logger = logging.getLogger(__name__)

# Соответствие исключений кодам К-10. Порядок ключей на поведение не влияет:
# тип ищется обходом по MRO (см. `_resolve`), поэтому наследник всегда побеждает
# родителя независимо от места в словаре.
class ProfileNotPublishable(drf.APIException):
    """Профиль не годен к публикации (К-2 п. 5, критерий 60.2).

    Отдельное исключение, а не `ValidationError`, потому что мастер поступает с
    ним иначе: показывает список мест и переводит фокус на первое. Для этого ему
    нужен путь к каждому полю, а не одно общее сообщение.

    Статус `409`, а не `400`: с запросом всё в порядке, не в порядке состояние
    черновика — и исправляется оно не повтором запроса, а правкой настройки.

    Живёт здесь, рядом с таблицей кодов, а не в обработчике маршрута: иначе
    таблица импортировала бы представление, а представление — таблицу.
    """

    status_code = 409
    default_code = "E_PROFILE_NOT_PUBLISHABLE"

    def __init__(self, violations) -> None:
        self.violations = list(violations)
        super().__init__(
            {
                "violations": [
                    {
                        "code": н.code,
                        "path": н.path,
                        "message": н.message,
                        "class": н.klass,
                    }
                    for н in self.violations
                ]
            }
        )


CODES: dict[type, tuple[str, int]] = {
    Http404: ("E_NOT_FOUND", 404),
    PermissionDenied: ("E_FORBIDDEN", 403),
    drf.NotFound: ("E_NOT_FOUND", 404),
    drf.PermissionDenied: ("E_FORBIDDEN", 403),
    drf.NotAuthenticated: ("E_AUTH", 401),
    drf.AuthenticationFailed: ("E_AUTH", 401),
    drf.ValidationError: ("E_VALIDATION", 400),
    # Метод не поддержан. Отдельной строкой, чтобы тело ответа было той же формы
    # К-10, что и у остальных отказов: без неё ответ собирал общий обработчик DRF.
    drf.MethodNotAllowed: ("E_VALIDATION", 405),
    drf.Throttled: ("E_LIMIT_EXCEEDED", 429),
    # Профиль не годен к публикации (К-2 п. 5). Без этой строки отказ выходил
    # бы общей ошибкой проверки, и мастер не нашёл бы, что подсветить:
    # `E_VALIDATION` не несёт ни класса запрета, ни пути к полю.
    ProfileNotPublishable: ("E_PROFILE_NOT_PUBLISHABLE", 409),
    DjangoValidation: ("E_VALIDATION", 400),
    # Наследует DjangoValidation, но наружу обязан выглядеть как «не найдено»:
    # иначе чужой объект отличим от несуществующего (К-10, ADR-0021).
    TenantMismatch: ("E_NOT_FOUND", 404),
    ConcurrencyError: ("E_CONFLICT", 409),
    VersionGap: ("E_CONFLICT", 409),
    # Наследует DomainError. Команда, отданная агрегату, которого нет в текущей
    # организации, — это «не найдено», а не «невозможно в текущем состоянии»:
    # 409 сообщил бы, что объект существует.
    AggregateNotFound: ("E_NOT_FOUND", 404),
    DomainError: ("E_CONFLICT", 409),
    # Ссылка на объект, которого нет в организации запроса. Это `400` с указанием
    # поля, а не `404`: не найден не сам объект запроса, а значение одного его поля.
    # Для чужого и для выдуманного идентификатора ответ одинаков, поэтому
    # неотличимость по К-10 сохраняется.
    UnknownReference: ("E_VALIDATION", 400),
}

HUMAN = {
    "E_AUTH": "Требуется вход в систему",
    "E_FORBIDDEN": "Недостаточно прав для этого действия",
    "E_NOT_FOUND": "Объект не найден",
    "E_CONFLICT": "Действие невозможно в текущем состоянии",
    "E_VALIDATION": "Проверьте правильность заполнения",
    "E_LIMIT_EXCEEDED": "Превышен допустимый предел",
    "E_INTERNAL": "Внутренняя ошибка. Обратитесь к администратору",
    # Профиль не годен к публикации (К-2 п. 5). Отдельный код, а не
    # `E_VALIDATION`, потому что мастер поступает с ним иначе: он подсвечивает
    # каждое названное место и переводит на первое фокус (критерий 60.2).
    "E_PROFILE_NOT_PUBLISHABLE": (
        "Профиль нельзя опубликовать: исправьте перечисленные места"
    ),
}


def build(code: str, message: str | None = None, *, target=None, field=None, details=None):
    body = {"code": code, "message": message or HUMAN.get(code, "Ошибка")}
    if target:
        body["target"] = target
    if field:
        body["field"] = field
    body["details"] = details or {}
    return {"error": body}


def _resolve(exc) -> tuple[str, int] | None:
    """Код и статус К-10 по типу исключения.

    Обход по MRO, а не перебор словаря. Перебор сопоставлял исключение с первым
    подходящим ключом, и наследник проигрывал родителю, если тот стоял выше:
    `TenantMismatch` наследует `ValidationError` и получал 400 вместо 404, то есть
    чужой объект становился отличим от несуществующего. Обход по MRO идёт от самого
    точного типа к базовому, поэтому порядок ключей словаря больше ничего не решает.
    """
    for klass in type(exc).__mro__:
        found = CODES.get(klass)
        if found is not None:
            return found
    return None


def handler(exc, context):
    """Обработчик исключений DRF."""
    # Отсутствие контекста организации — ошибка программиста, а не пользователя:
    # обработчик не установил тенанта. Наружу отдаём общую ошибку, в журнал —
    # подробность, чтобы это нашли и починили.
    # Маршрут без объявленной политики (RBAC-00) — ошибка программиста, как и
    # отсутствие контекста организации. Наружу общая ошибка, в журнал — подробность.
    if isinstance(exc, (TenantContextMissing, RouteWithoutPolicy)):
        logger.error("Отказ по вине кода, не пользователя: %s", exc, exc_info=True)
        return Response(build("E_INTERNAL"), status=500)

    resolved = _resolve(exc)
    if resolved is not None:
        code, status = resolved
        message = _message_for(exc, code)
        details = _details_for(exc)
        return Response(
            build(code, message, field=_field_for(exc), details=details),
            status=status,
        )

    response = drf_handler(exc, context)
    if response is not None:
        return Response(build("E_VALIDATION", str(exc)), status=response.status_code)

    logger.exception("Необработанная ошибка API")
    return Response(build("E_INTERNAL"), status=500)


def _message_for(exc, code: str) -> str:
    # Доменные ошибки сформулированы по-русски и предназначены человеку —
    # их показываем как есть. Остальное заменяем общей формулировкой, чтобы
    # не раскрывать устройство системы.
    #
    # Исключение — отсутствие агрегата: наружу идёт ровно тот же текст, что и у
    # любого другого «не найдено». Формулировка вроде «заявка не создана» выдала бы,
    # что искали именно заявку, а чужой объект обязан быть неотличим от
    # несуществующего (К-10, ADR-0021).
    if isinstance(exc, AggregateNotFound):
        return HUMAN["E_NOT_FOUND"]
    if isinstance(exc, (DomainError, ConcurrencyError, VersionGap)):
        return str(exc)
    if isinstance(exc, drf.ValidationError):
        return HUMAN["E_VALIDATION"]
    return HUMAN.get(code, "Ошибка")


def _field_for(exc) -> str | None:
    """Указатель JSON Pointer на поле, из-за которого отказ (ADR-0019).

    Берётся с исключения, если оно его несёт. Так слой представления не обязан
    знать про каждый тип ошибки отдельно: поле объявляет тот, кто отказывает,
    потому что только он знает, какое поле виновато.
    """
    return getattr(exc, "field", None)


def _details_for(exc) -> dict:
    if isinstance(exc, ProfileNotPublishable):
        # Список мест — это и есть подробность отказа: по нему мастер
        # подсвечивает поля и переводит фокус на первое (критерий 60.2).
        # Без этой ветки подробность терялась бы, и отказ нёс бы одно общее
        # сообщение.
        return {
            "violations": [
                {
                    "code": н.code,
                    "path": н.path,
                    "message": н.message,
                    "class": н.klass,
                }
                for н in exc.violations
            ]
        }
    if isinstance(exc, drf.ValidationError) and isinstance(exc.detail, dict):
        return {str(k): v for k, v in exc.detail.items()}
    return {}
