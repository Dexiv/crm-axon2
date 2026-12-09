"""Замер времени отклика списков (ТЗ 3.4.2).

Требование: не менее 95 % запросов CRM завершаются за 2 секунды.

Меряется полный путь — HTTP, аутентификация, проверка прав, выборка,
сериализация, — а не время запроса к базе. Замер только по базе показал бы
красивое число, не относящееся к требованию.

Отдельно считается число запросов к базе на страницу: по критерию R2.4 оно не
должно расти с числом строк на странице. Рост означает выборку по одной записи
на строку, и на целевых объёмах это и съедает секунды.

    docker compose run --rm backend python manage.py measure_api --slug loadtest
"""

from __future__ import annotations

import statistics
import time

from django.conf import settings
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.core.management.base import BaseCommand
from django.db import connection

from axon.core.tenancy import system_scope
from axon.organizations.models import Organization, User

SLA_SECONDS = 2.0
PASSWORD = "measure12345"


class Command(BaseCommand):
    help = "Замерить время отклика списков на текущих объёмах"

    def add_arguments(self, parser) -> None:
        parser.add_argument("--slug", type=str, default="loadtest")
        parser.add_argument("--repeat", type=int, default=100)
        parser.add_argument("--limit", type=int, default=50)

    def handle(self, *args, **options) -> None:
        # Тестовый клиент обращается к хосту `testserver`. При выключенной
        # отладке Django проверяет имя хоста и отвечает 400, поэтому на время
        # замера добавляем его в список разрешённых. Мерить с включённой
        # отладкой нельзя: она накапливает журнал запросов и искажает время.
        if "testserver" not in settings.ALLOWED_HOSTS:
            settings.ALLOWED_HOSTS = list(settings.ALLOWED_HOSTS) + ["testserver"]

        with system_scope():
            organization = Organization.objects.filter(slug=options["slug"]).first()
            if organization is None:
                self.stderr.write(f"Организация {options['slug']} не найдена")
                return
            user, _ = User.objects.get_or_create(
                email=f"measure-{options['slug']}@axon.local",
                defaults={"organization": organization, "role": User.Role.STAFF},
            )
            user.organization = organization
            user.set_password(PASSWORD)
            user.save()

        client = Client()
        assert client.login(username=user.email, password=PASSWORD), "вход не удался"

        limit = options["limit"]
        scenarios = {
            "список заявок": f"/api/requests?limit={limit}",
            "заявки по статусу": f"/api/requests?status=done&limit={limit}",
            "список диалогов": f"/api/dialogs?limit={limit}",
            "диалоги без сотрудника": f"/api/dialogs?free=1&limit={limit}",
        }

        self.stdout.write(
            f"\nОбъёмы: см. вывод generate_data. Повторов на сценарий: "
            f"{options['repeat']}, строк на странице: {limit}\n"
        )
        self.stdout.write(
            f"{'сценарий':<26}{'p50':>9}{'p95':>9}{'max':>9}"
            f"{'≤2 с':>8}{'запросов':>10}"
        )

        failed = False
        for title, url in scenarios.items():
            timings, queries = self._run(client, url, options["repeat"])
            if not timings:
                continue
            p50 = statistics.median(timings)
            p95 = sorted(timings)[max(0, int(len(timings) * 0.95) - 1)]
            within = sum(1 for t in timings if t <= SLA_SECONDS) / len(timings)
            ok = within >= 0.95
            failed = failed or not ok
            mark = "" if ok else "  ← не проходит"
            self.stdout.write(
                f"{title:<26}{p50:>8.3f}с{p95:>8.3f}с{max(timings):>8.3f}с"
                f"{within * 100:>7.0f}%{queries:>10}{mark}"
            )

        # Независимость числа запросов от размера страницы — критерий R2.4.
        self.stdout.write("\nЧисло запросов к базе при разном размере страницы:")
        for size in (5, 50, 200):
            _, count = self._run(client, f"/api/requests?limit={size}", 1)
            self.stdout.write(f"  строк {size:>4}: запросов {count}")

        self.stdout.write("")
        if failed:
            self.stdout.write(self.style.ERROR("Требование ТЗ 3.4.2 не выполнено"))
        else:
            self.stdout.write(
                self.style.SUCCESS("Требование ТЗ 3.4.2 выполнено на этих объёмах")
            )

    @staticmethod
    def _run(client: Client, url: str, repeat: int) -> tuple[list[float], int]:
        timings: list[float] = []
        queries = 0
        for index in range(repeat):
            if index == 0:
                with CaptureQueriesContext(connection) as captured:
                    started = time.perf_counter()
                    response = client.get(url)
                    timings.append(time.perf_counter() - started)
                queries = len(captured)
            else:
                started = time.perf_counter()
                response = client.get(url)
                timings.append(time.perf_counter() - started)
            if response.status_code != 200:
                raise RuntimeError(f"{url} вернул {response.status_code}")
        return timings, queries
