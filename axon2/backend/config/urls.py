"""Корневая схема адресов. Наполняется по мере появления разделов API."""

from django.db import connection
from django.http import JsonResponse
from django.urls import include, path


def healthz(request):
    """Проверка живости стенда: отвечает ли приложение и доступна ли база.

    Модель не вызывается намеренно: по инварианту АИ-14 сбой поставщика модели
    не должен влиять на готовность CRM, а значит и на эту проверку.
    """
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
        database = "ok"
    except Exception as exc:  # noqa: BLE001
        return JsonResponse(
            {"status": "degraded", "database": str(exc)}, status=503
        )
    return JsonResponse({"status": "ok", "database": database})


urlpatterns = [
    path("healthz", healthz, name="healthz"),
    path("api/", include("axon.api.urls")),
]
