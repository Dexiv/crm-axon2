"""Приложение Celery (ADR-0001).

Два пула: `assistant` для ходов ассистента и `service` для обслуживающих задач.
Они не смешиваются — тяжёлая выгрузка не должна занимать слот хода и нарушать
срок 60 с по причине, не связанной с моделью.
"""

import os

from celery import Celery

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")

app = Celery("axon")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()
