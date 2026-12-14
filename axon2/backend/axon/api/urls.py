"""Адреса API.

Каждый маршрут обязан иметь объявленную политику в `axon/api/policy.py`: маршрут
без политики закрыт, и это проверяет тест (RBAC-00).
"""

from django.urls import path

from axon.api import cards, chat, profiles, views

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
    path(
        "requests/<uuid:aggregate_id>/status",
        cards.RequestStatusView.as_view(),
        name="request-status",
    ),
    path("dialogs/<uuid:aggregate_id>", cards.DialogCardView.as_view(), name="dialog-card"),
    path(
        "dialogs/<uuid:aggregate_id>/messages",
        cards.DialogMessagesView.as_view(),
        name="dialog-messages",
    ),
    path(
        "dialogs/<uuid:aggregate_id>/staff-messages",
        cards.DialogStaffMessageView.as_view(),
        name="dialog-staff-message",
    ),
    path(
        "dialogs/<uuid:aggregate_id>/takeover",
        cards.DialogTakeoverView.as_view(),
        name="dialog-takeover",
    ),
    path(
        "dialogs/<uuid:aggregate_id>/release",
        cards.DialogReleaseView.as_view(),
        name="dialog-release",
    ),
    path(
        "dialogs/<uuid:aggregate_id>/stream",
        cards.DialogStreamView.as_view(),
        name="dialog-stream",
    ),
    # Веб-чат клиента (К-12). Идентификатор диалога в адресах отсутствует
    # намеренно: он берётся из сессии, поэтому подменять нечего.
    path("profile/schema", profiles.ProfileSchemaView.as_view(), name="profile-schema"),
    path("profile/draft", profiles.ProfileDraftView.as_view(), name="profile-draft"),
    path(
        "profile/validate", profiles.ProfileValidateView.as_view(), name="profile-validate"
    ),
    path(
        "profile/preview", profiles.ProfilePreviewView.as_view(), name="profile-preview"
    ),
    path(
        "profile/publish", profiles.ProfilePublishView.as_view(), name="profile-publish"
    ),
    path(
        "profile/versions",
        profiles.ProfileVersionListView.as_view(),
        name="profile-versions",
    ),
    path(
        "profile/rollback", profiles.ProfileRollbackView.as_view(), name="profile-rollback"
    ),
    path(
        "profile/sandbox", profiles.ProfileSandboxView.as_view(), name="profile-sandbox"
    ),
    path("profile/export", profiles.ProfileExportView.as_view(), name="profile-export"),
    path("profile/import", profiles.ProfileImportView.as_view(), name="profile-import"),
    path("chat/session", chat.ChatSessionView.as_view(), name="chat-session"),
    path("chat/messages", chat.ChatMessagesView.as_view(), name="chat-messages"),
    path("chat/stream", chat.ChatStreamView.as_view(), name="chat-stream"),
]
