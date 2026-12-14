"""Настройки AXON-2.

Решения зафиксированы в ADR-0004 (стек) и ADR-0001 (очередь и пулы воркеров).
Значения, зависящие от окружения, берутся из переменных среды: ключи и пароли
в репозитории не хранятся (ТЗ 3.3.2).
"""

from __future__ import annotations

import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent


def env(name: str, default: str | None = None, *, required: bool = False) -> str:
    value = os.environ.get(name, default)
    if required and not value:
        raise RuntimeError(
            f"Переменная окружения {name} обязательна. См. .env.example."
        )
    return value or ""


# ─────────────────────────── основное ───────────────────────────

SECRET_KEY = env("DJANGO_SECRET_KEY", "dev-only-not-for-production")
DEBUG = env("DJANGO_DEBUG", "0") == "1"
ALLOWED_HOSTS = [h for h in env("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",") if h]

INSTALLED_APPS = [
    "django.contrib.contenttypes",
    "django.contrib.auth",
    "django.contrib.sessions",
    "django.contrib.staticfiles",
    "rest_framework",
    "drf_spectacular",
    # Ядро и прикладные пакеты (ADR-0005, матрица зависимостей)
    "axon.organizations",
    "axon.core.events",
    "axon.clients",
    "axon.profiles",
    "axon.projections",
    # Предметные адаптеры (К-3). Каждый регистрируется в реестре сам, из своего
    # `ready()`: ядру знать реализации запрещено (АИ-1), поэтому «подключить
    # новый вид бизнеса» — это новый пакет и строка здесь, без правки ядра.
    # Порядок строк на работу не влияет: реестр ищет по паре «имя и версия».
    "axon.adapters.hotel",
    "axon.adapters.sport",
    # Поставщики языковой модели (ADR-0003). Выбор — значением
    # AXON_LLM_PROVIDER, без ветвлений в оркестраторе хода.
    "axon.providers",
    # Ходы ассистента и телеметрия (К-4, К-9)
    "axon.assistant",
    # Испытательный раннер (роль R9). В рабочей сборке не участвует: он только
    # прогоняет сценарии и пишет отчёты, своих таблиц и маршрутов не имеет.
    "axon.qa",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    # Устанавливает организацию текущего запроса из сессии (АИ-10).
    # Обязан идти после аутентификации и до любых обработчиков.
    "axon.infra.middleware.TenantContextMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
AUTH_USER_MODEL = "organizations.User"

# Движок шаблонов. Своих страниц у бэкенда нет — фронтенд отдельный, — но без этой
# настройки список шаблонизаторов пуст, и любой запрос с `Accept: text/html` падал
# с `TemplateDoesNotExist` в `500`, записывая трассировку в журнал. Отдать браузеру
# внятный ответ дешевле, чем объяснять пятисотую на защите.
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        # Нужно отрисовщику браузерного интерфейса DRF: его шаблоны лежат
        # в самом пакете rest_framework.
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
            ]
        },
    }
]

# ─────────────────────────── база данных ───────────────────────────

DATABASES = {
    "default": {
        # Не стандартный движок, а надстройка над ним: перед работой курсора она
        # сообщает базе текущую организацию, чтобы сработали политики построчной
        # защиты. Подробности и границы этой защиты — в axon/infra/db/base.py.
        "ENGINE": "axon.infra.db",
        "NAME": env("POSTGRES_DB", "axon"),
        # Две роли, и это не избыточность. Владелец (POSTGRES_USER) создаёт таблицы
        # и применяет миграции. Приложение работает ролью без прав суперпользователя
        # и без владения таблицами: только у такой роли можно отобрать UPDATE,
        # DELETE и TRUNCATE на журнале, как требует К-11 п. 1. Владелец вернул бы их
        # себе сам. По умолчанию здесь владелец, чтобы `migrate` работал без
        # дополнительных переменных; рабочему процессу AXON_DB_USER выставляется.
        "USER": env("AXON_DB_USER", env("POSTGRES_USER", "axon")),
        "PASSWORD": env("AXON_DB_PASSWORD", env("POSTGRES_PASSWORD", "axon")),
        "HOST": env("POSTGRES_HOST", "127.0.0.1"),
        "PORT": env("POSTGRES_PORT", "5432"),
        # Транзакция на запрос: смена статуса и запись события в истории
        # обязаны быть атомарны (К-11, ТЗ 3.1.2).
        "ATOMIC_REQUESTS": True,
        "CONN_MAX_AGE": 60,
    }
}

# Роль, которой работает приложение (ADR-0023), и её пароль. Имя задано здесь, а не в
# миграции: миграция создаёт ровно ту роль, которой потом подключается приложение, и
# расхождение этих двух имён выглядело бы как отказ базы в правах.
#
# Миграции применяются сервисом с правами владельца, где AXON_DB_USER не выставлен,
# поэтому значение по умолчанию обязано совпадать со значением в docker-compose.yml.
# Переопределяя AXON_DB_USER, его надо выставить и для запуска миграций.
AXON_APP_DB_ROLE = env("AXON_DB_USER", "axon_app")
AXON_APP_DB_PASSWORD = env("AXON_DB_PASSWORD", "axon_app")
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# ─────────────────────────── время и язык ───────────────────────────

# АИ-9: в базе время всегда в UTC. Часовой пояс показа берётся из профиля
# организации, а не из настроек приложения.
TIME_ZONE = "UTC"
USE_TZ = True

# ТЗ 3.3.3: интерфейс и контрольные диалоги на русском языке.
LANGUAGE_CODE = "ru-ru"
USE_I18N = True

# ─────────────────────────── очередь ───────────────────────────

# ADR-0001: два пула, они не смешиваются. Тяжёлая обслуживающая задача не
# должна занимать слот хода ассистента, иначе срок 60 с нарушается по причине,
# не связанной с моделью.
CELERY_BROKER_URL = env("REDIS_URL", "redis://127.0.0.1:6379/0")

CELERY_RESULT_BACKEND = None
CELERY_TASK_DEFAULT_QUEUE = "service"
CELERY_TASK_ROUTES = {
    "axon.workers.assistant.*": {"queue": "assistant"},
}
# Какие модули задач воркер обязан импортировать при старте.
#
# Без этой строки воркер поднимается с ПУСТЫМ списком задач и отвечает на каждую
# «Received unregistered task». Автопоиск Celery ищет модуль `tasks.py` внутри
# приложений Django, а задачи лежат в `axon/workers/` — это не приложение и не
# `tasks.py`, и найти их ему неоткуда.
#
# Ошибка не видна ни одному тесту: тесты зовут функции задач напрямую, а в
# прогоне с откатом транзакции задача в очередь и не уходит. Обнаружилась она
# при первом живом запуске — и это ровно тот случай, ради которого живой запуск
# и нужен.
CELERY_IMPORTS = (
    "axon.workers.assistant",
    "axon.workers.watchdog",
)
CELERY_TASK_ACKS_LATE = True
CELERY_WORKER_PREFETCH_MULTIPLIER = 1

# Срок хода ассистента (ТЗ 3.4.2). Хранится в самой записи хода, здесь —
# значение по умолчанию для новых ходов.
ASSISTANT_TURN_DEADLINE_SECONDS = 60
ASSISTANT_TIMEOUT_NOTICE_SECONDS = 5
ASSISTANT_MAX_CORRECTIONS = 2

# Как часто сторож ищет просроченные ходы. Уведомление клиенту обязано уйти не
# позднее 5 с после срабатывания лимита (ТЗ 3.4.2), поэтому проход идёт заметно
# чаще: между «срок вышел» и «сторож это заметил» и так есть целый интервал.
ASSISTANT_WATCHDOG_INTERVAL_SECONDS = 2

# Режим проверки ответа (К-6): `enforce` — не пропускать ответ, не прошедший
# проверку; `observe` — правила работают и пишут записи, но отправку не
# блокируют. Наблюдение нужно роли R9 для измерения частоты срабатываний без
# влияния на пользователей (ТЗ 6.3.3), и по умолчанию оно выключено: режим, в
# котором проверка ничего не останавливает, не должен включаться случайно.
AXON_VERIFICATION_MODE = env("AXON_VERIFICATION_MODE", "enforce")

CELERY_BEAT_SCHEDULE = {
    "sweep-assistant-deadlines": {
        "task": "axon.workers.watchdog.sweep_deadlines",
        "schedule": ASSISTANT_WATCHDOG_INTERVAL_SECONDS,
        # Сторож идёт обслуживающим пулом, а не пулом ходов: иначе он занимал бы
        # слот, предназначенный для ответа клиенту (ADR-0001).
        "options": {"queue": "service"},
    },
}

# ──────────────────────────── Поставщик модели ────────────────────────────
#
# Замена поставщика — значение настройки, а не правка кода (ТЗ 3.2.2, ADR-0003).
# По умолчанию стоит заглушка: случайный запуск без явной настройки не должен
# ни стоить денег, ни ходить в сеть. Зачётные прогоны включают поставщика явно.
AXON_LLM_PROVIDER = env("AXON_LLM_PROVIDER", "fake")

# Ключ поставщика живёт только в окружении сервера: ни в профиле, ни в базе, ни
# в журнале его нет (АИ-2, К-1.3).
AXON_GEMINI_API_KEY = env("AXON_GEMINI_API_KEY", "")
AXON_GEMINI_MODEL = env("AXON_GEMINI_MODEL", "gemini-3.8-flash")

# Предел токенов рассуждения. Пусто — модель решает сама; `0` — рассуждение
# выключено. Настройка нужна из-за срока хода: рассуждение тратит и время, и
# выходные токены (замер 14.12.2026 — журнал Р-41).
AXON_GEMINI_THINKING_BUDGET = env("AXON_GEMINI_THINKING_BUDGET", "")

# Второй внешний поставщик (ADR-0003). Нужен не для запаса, а как доказательство
# заменяемости: одна реализация плюс наша же заглушка её не доказывают.
AXON_OPENROUTER_API_KEY = env("AXON_OPENROUTER_API_KEY", "")
AXON_OPENROUTER_MODEL = env("AXON_OPENROUTER_MODEL", "")

# ─────────────────────────── API ───────────────────────────

REST_FRAMEWORK = {
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "EXCEPTION_HANDLER": "axon.api.errors.handler",
    # JSON первым: он и есть ответ API, его формат задан К-10. Браузерный интерфейс
    # DRF добавляется только на отладочном стенде — там он нужен, чтобы войти и
    # походить по разделам руками, без него браузер даже не может отправить вход.
    # В рабочей сборке его нет: это лишняя поверхность у службы, которая отдаёт
    # данные отдельному фронтенду, а не страницы.
    "DEFAULT_RENDERER_CLASSES": (
        ["rest_framework.renderers.JSONRenderer"]
        + (["rest_framework.renderers.BrowsableAPIRenderer"] if DEBUG else [])
    ),
    # Сессия, а не токен: рабочее место — это браузер, а cookie сессии
    # недоступна скриптам страницы (ТЗ 3.3.2).
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework.authentication.SessionAuthentication",
    ],
    # Закрыто по умолчанию: новый обработчик без явного разрешения недоступен,
    # а не открыт всем.
    "DEFAULT_PERMISSION_CLASSES": [
        "rest_framework.permissions.IsAuthenticated",
    ],
}

SPECTACULAR_SETTINGS = {
    "TITLE": "AXON-2",
    "VERSION": "0.1.0",
    "SERVE_INCLUDE_SCHEMA": False,
}

# ─────────────────────────── безопасность ───────────────────────────

# ТЗ 3.3.2: хеширование паролей. Параметры подбираются замером на целевом
# сервере (вопрос В-13 журнала расхождений).
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.Argon2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
]

SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG
SECURE_CONTENT_TYPE_NOSNIFF = True

# Сессия клиента веб-чата (К-12, ADR-0013).
CLIENT_SESSION_TTL_DAYS = 30
CLIENT_SESSION_COOKIE = "axon_client"

STATIC_URL = "static/"
