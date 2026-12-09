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

from axon.core.events.aggregate import DomainError
from axon.core.events.models import ConcurrencyError, VersionGap
from axon.core.tenancy import TenantContextMissing, TenantMismatch

logger = logging.getLogger(__name__)

# Соответствие исключений кодам К-10.
CODES: dict[type, tuple[str, int]] = {
    Http404: ("E_NOT_FOUND", 404),
    PermissionDenied: ("E_FORBIDDEN", 403),
    drf.NotFound: ("E_NOT_FOUND", 404),
    drf.PermissionDenied: ("E_FORBIDDEN", 403),
    drf.NotAuthenticated: ("E_AUTH", 401),
    drf.AuthenticationFailed: ("E_AUTH", 401),
    drf.ValidationError: ("E_VALIDATION", 400),
    drf.Throttled: ("E_LIMIT_EXCEEDED", 429),
    DjangoValidation: ("E_VALIDATION", 400),
    TenantMismatch: ("E_NOT_FOUND", 404),
    ConcurrencyError: ("E_CONFLICT", 409),
    VersionGap: ("E_CONFLICT", 409),
    DomainError: ("E_CONFLICT", 409),
}

HUMAN = {
    "E_AUTH": "Требуется вход в систему",
    "E_FORBIDDEN": "Недостаточно прав для этого действия",
    "E_NOT_FOUND": "Объект не найден",
    "E_CONFLICT": "Действие невозможно в текущем состоянии",
    "E_VALIDATION": "Проверьте правильность заполнения",
    "E_LIMIT_EXCEEDED": "Превышен допустимый предел",
    "E_INTERNAL": "Внутренняя ошибка. Обратитесь к администратору",
}


def build(code: str, message: str | None = None, *, target=None, field=None, details=None):
    body = {"code": code, "message": message or HUMAN.get(code, "Ошибка")}
    if target:
        body["target"] = target
    if field:
        body["field"] = field
    body["details"] = details or {}
    return {"error": body}


def handler(exc, context):
    """Обработчик исключений DRF."""
    # Отсутствие контекста организации — ошибка программиста, а не пользователя:
    # обработчик не установил тенанта. Наружу отдаём общую ошибку, в журнал —
    # подробность, чтобы это нашли и починили.
    if isinstance(exc, TenantContextMissing):
        logger.error("Контекст организации не установлен: %s", exc, exc_info=True)
        return Response(build("E_INTERNAL"), status=500)

    for exc_type, (code, status) in CODES.items():
        if isinstance(exc, exc_type):
            message = _message_for(exc, code)
            details = _details_for(exc)
            return Response(build(code, message, details=details), status=status)

    response = drf_handler(exc, context)
    if response is not None:
        return Response(build("E_VALIDATION", str(exc)), status=response.status_code)

    logger.exception("Необработанная ошибка API")
    return Response(build("E_INTERNAL"), status=500)


def _message_for(exc, code: str) -> str:
    # Доменные ошибки сформулированы по-русски и предназначены человеку —
    # их показываем как есть. Остальное заменяем общей формулировкой, чтобы
    # не раскрывать устройство системы.
    if isinstance(exc, (DomainError, ConcurrencyError, VersionGap)):
        return str(exc)
    if isinstance(exc, drf.ValidationError):
        return HUMAN["E_VALIDATION"]
    return HUMAN.get(code, "Ошибка")


def _details_for(exc) -> dict:
    if isinstance(exc, drf.ValidationError) and isinstance(exc.detail, dict):
        return {str(k): v for k, v in exc.detail.items()}
    return {}
