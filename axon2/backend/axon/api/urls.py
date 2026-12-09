"""Адреса API."""

from django.urls import path

from axon.api import cards, views

urlpatterns = [
    path("auth/login", views.LoginView.as_view(), name="login"),
    path("auth/logout", views.LogoutView.as_view(), name="logout"),
    path("auth/me", views.WhoAmIView.as_view(), name="whoami"),
    path("requests", views.RequestListView.as_view(), name="request-list"),
    path("dialogs", views.DialogListView.as_view(), name="dialog-list"),
    # Преобразователь `uuid` отсекает негодный идентификатор до представления:
    # адрес просто не совпадает, и ответ — тот же `404` в формате К-10, что и у
    # несуществующего объекта. Проверять формат идентификатора в коде не нужно.
    path("requests/<uuid:aggregate_id>", cards.RequestCardView.as_view(), name="request-card"),
    path("dialogs/<uuid:aggregate_id>", cards.DialogCardView.as_view(), name="dialog-card"),
    path(
        "dialogs/<uuid:aggregate_id>/messages",
        cards.DialogMessagesView.as_view(),
        name="dialog-messages",
    ),
]
