"""Списки заявок и диалогов (ТЗ 3.1.2).

Изоляция тенантов здесь не реализуется заново: выборка идёт через менеджер,
который уже отфильтрован организацией из сессии (АИ-10). Поэтому в коде
представления нет ни одного условия по организации — и добавить его нельзя
забыть.

Порядок проверок по К-10 соблюдается сам: список строится из уже отфильтрованного
набора, поэтому чужих строк в нём не бывает ни при каких правах.
"""

from __future__ import annotations

from django.contrib.auth import authenticate, login, logout
from rest_framework import serializers
from rest_framework.generics import ListAPIView
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

from axon.api import policy
from axon.api.errors import build
from axon.api.pagination import DialogCursorPagination, ListCursorPagination
from axon.core.request.aggregate import Status
from axon.projections.models import DialogListItem, RequestListItem


class ByPolicy(BasePermission):
    """Разрешение по объявленной политике маршрута (RBAC-00).

    Роль в коде обработчика не упоминается: она объявлена в `axon/api/policy.py`
    по имени маршрута. Поэтому права можно перечислить и сверить с матрицей ТЗ,
    а маршрут, которого в таблице нет, закрыт.

    Применяется там, где объекта в запросе нет: списки, вход, сведения о себе.
    У карточек проверка роли обязана идти ПОСЛЕ поиска объекта, иначе чужой
    объект отдаст `403` вместо `404` (К-10, ADR-0021), — там политика
    спрашивается из `AggregateCardView._check_order`.
    """

    def has_permission(self, request, view) -> bool:
        # `require`, а не `allows`: он различает «нет сессии» (401) и «не та
        # роль» (403), а DRF по возвращённому False всегда даёт один код.
        policy.require(_route_name(request), request.user)
        return True


def _route_name(request) -> str | None:
    match = getattr(request, "resolver_match", None)
    return getattr(match, "url_name", None) if match else None


# ─────────────────────────── заявки ───────────────────────────


class RequestListSerializer(serializers.ModelSerializer):
    class Meta:
        model = RequestListItem
        fields = (
            "aggregate_id",
            "number",
            "status",
            "assignee_id",
            "dialog_id",
            "fields",
            "created_at",
            "updated_at",
        )


class RequestListView(ListAPIView):
    serializer_class = RequestListSerializer
    pagination_class = ListCursorPagination
    permission_classes = [ByPolicy]

    def get_queryset(self):
        # Выборка строится в методе, а не атрибутом класса: атрибут вычислился
        # бы при импорте модуля, когда контекста организации ещё нет, и упал бы
        # с TenantContextMissing.
        queryset = RequestListItem.objects.all()

        status = self.request.query_params.get("status")
        if status:
            # Значение сверяется с перечнем, а не передаётся в выборку как есть.
            # Неизвестный статус — это ошибка в запросе, и ответить на неё надо
            # `400` с указанием поля, а не пустым списком, который выглядит как
            # «заявок нет». Попутно это закрывает отказ базы на недопустимых
            # символах: нулевой байт в тексте PostgreSQL не принимает, и запрос
            # превращался во внутреннюю ошибку.
            if status not in Status.ALL:
                raise serializers.ValidationError(
                    {"status": f"Допустимые значения: {', '.join(Status.ALL)}"}
                )
            queryset = queryset.filter(status=status)

        if self.request.query_params.get("mine") == "1":
            queryset = queryset.filter(assignee_id=self.request.user.id)

        return queryset


# ─────────────────────────── диалоги ───────────────────────────


class DialogListSerializer(serializers.ModelSerializer):
    class Meta:
        model = DialogListItem
        fields = (
            "aggregate_id",
            "client_id",
            "channel",
            "assigned_to_human",
            "handoff_reason",
            "closed",
            "message_count",
            "last_message_at",
            "last_message_preview",
        )


class DialogListView(ListAPIView):
    serializer_class = DialogListSerializer
    pagination_class = DialogCursorPagination
    permission_classes = [ByPolicy]

    def get_queryset(self):
        # Пробные разговоры администратора из списка исключены (К-2 п. 6,
        # ADR-0025): сотрудник разбирает обращения клиентов, а проверка
        # черновика — не обращение. Попади она в список, сотрудник пошёл бы
        # отвечать на разговор, который никто не вёл.
        queryset = DialogListItem.objects.exclude(last_message_at=None).exclude(
            is_sandbox=True
        )

        if self.request.query_params.get("free") == "1":
            # Очередь без сотрудника — то, что разбирают в первую очередь.
            queryset = queryset.filter(assigned_to_human=None, closed=False)

        return queryset


# ─────────────────────────── вход ───────────────────────────


class LoginView(APIView):
    """Вход сотрудника.

    Организация берётся из учётной записи, а не из запроса (АИ-10): в теле
    передаются только почта и пароль.
    """

    # Аутентификация отключена намеренно: сессии до входа нет, а проверка её
    # отсутствия дала бы 401 на сам вход. Доступность без сессии при этом не
    # «вписана молча», а объявлена в таблице политик как anonymous (RBAC-00).
    authentication_classes: list = []
    permission_classes = [ByPolicy]

    def post(self, request):
        user = authenticate(
            request,
            username=request.data.get("email"),
            password=request.data.get("password"),
        )
        if user is None or not user.is_active:
            return Response(
                build("E_AUTH", "Неверная почта или пароль"), status=401
            )
        login(request, user)
        return Response(
            {
                "user": {
                    "id": str(user.id),
                    "email": user.email,
                    "role": user.role,
                    "organization": str(user.organization_id),
                }
            }
        )


class LogoutView(APIView):
    permission_classes = [ByPolicy]

    def post(self, request):
        logout(request)
        return Response(status=204)


class WhoAmIView(APIView):
    permission_classes = [ByPolicy]

    def get(self, request):
        user = request.user
        return Response(
            {
                "id": str(user.id),
                "email": user.email,
                "role": user.role,
                "organization": str(user.organization_id),
            }
        )
