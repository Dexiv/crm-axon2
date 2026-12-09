"""Адреса API."""

from django.urls import path

from axon.api import views

urlpatterns = [
    path("auth/login", views.LoginView.as_view(), name="login"),
    path("auth/logout", views.LogoutView.as_view(), name="logout"),
    path("auth/me", views.WhoAmIView.as_view(), name="whoami"),
    path("requests", views.RequestListView.as_view(), name="request-list"),
    path("dialogs", views.DialogListView.as_view(), name="dialog-list"),
]
