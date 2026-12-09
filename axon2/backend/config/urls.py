"""Корневая схема адресов. Наполняется по мере появления разделов API."""

from django.conf import settings
from django.db import connection
from django.http import JsonResponse
from django.urls import include, path

from axon.api import errors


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


def not_found(request, exception=None):
    """Единый формат К-10 для адреса, которого нет.

    Без этого обработчика Django отдаёт свою страницу `404` разметкой HTML, и клиент,
    разбирающий ответы как JSON, на несуществующем адресе падает на разборе вместо
    того, чтобы прочитать код ошибки. Формат ответа обязан быть один на все отказы.
    """
    return JsonResponse(errors.build("E_NOT_FOUND"), status=404)


def server_error(request):
    """То же для внутренней ошибки: наружу код и формулировка, подробности — в журнал."""
    return JsonResponse(errors.build("E_INTERNAL"), status=500)


handler404 = not_found
handler500 = server_error

urlpatterns = [
    path("healthz", healthz, name="healthz"),
    path("api/", include("axon.api.urls")),
]

if settings.DEBUG:
    # Страница входа браузерного интерфейса DRF — только для отладочного стенда.
    # Боевой вход идёт через `POST /api/auth/login`, его и использует фронтенд;
    # эта страница нужна, чтобы раздел можно было открыть и пройти руками в
    # браузере, а не собирать запросы вручную. В рабочей сборке её нет.
    urlpatterns += [path("api-auth/", include("rest_framework.urls"))]
