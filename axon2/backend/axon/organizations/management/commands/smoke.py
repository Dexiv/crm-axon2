"""Проверка живьём: изоляция тенантов и журнал событий.

Запуск:
    docker compose run --rm backend python manage.py smoke

Команда создаёт две организации, затем пытается сделать всё то, что архитектура
обязана запрещать, и печатает результат каждой попытки. Это не тест, а именно
демонстрация: её можно показать руководителю и комиссии.

Данные остаются в базе. Повторный запуск создаёт новые организации с новыми
идентификаторами, поэтому запускать можно сколько угодно раз.
"""

from __future__ import annotations

import uuid

from django.core.management.base import BaseCommand
from django.db import transaction

from axon.core.events.models import (
    AggregateType,
    ConcurrencyError,
    EventLog,
    NewEvent,
    VersionGap,
    append,
    current_version,
    load,
)
from axon.core.events.aggregate import DomainError
from axon.core.dialog.aggregate import Dialog
from axon.core.request.aggregate import Request, Status
from axon.core.references import UnknownReference
from axon.core.tenancy import (
    TenantContextMissing,
    organization_scope,
    system_scope,
)
from axon.core.ports.domain_adapter import AdapterContext
from axon.adapters.hotel import testkit as hotel_testkit
from axon.adapters.registry import registry
from axon.adapters.sport import testkit as sport_testkit
from axon.clients.models import Client
from axon.organizations.models import Organization, User
from axon.profiles.services import publish
from axon.projections.models import DialogListItem, RequestListItem
from axon.projections.projector import rebuild

OK = "  ✔"
FAIL = "  ✘"

# Постоянные почта и пароль: иначе после каждого прогона пришлось бы заново
# выписывать их из вывода. Учётная запись переезжает в свежую организацию, чтобы
# в списках были данные этого прогона.
STAFF_EMAIL = "staff@axon.local"
STAFF_PASSWORD = "axon12345"


class Command(BaseCommand):
    help = "Демонстрация изоляции тенантов и журнала событий на живой базе"

    def handle(self, *args, **options) -> None:
        self.failures = 0
        suffix = uuid.uuid4().hex[:6]

        with system_scope():
            alpha = Organization.objects.create(
                name=f"Гостиница Альфа {suffix}",
                slug=f"alpha-{suffix}",
                widget_key=uuid.uuid4().hex,
            )
            beta = Organization.objects.create(
                name=f"Спортклуб Бета {suffix}",
                slug=f"beta-{suffix}",
                widget_key=uuid.uuid4().hex,
            )

            # Сотрудники создаются сразу, а не в конце: перехват диалога проверяет,
            # что сотрудник принадлежит этой организации (ISO-06), поэтому
            # случайный идентификатор вместо настоящей учётной записи больше не
            # годится — и это правильно, раньше демонстрация показывала перехват
            # несуществующим человеком.
            user_alpha = self._staff_account(STAFF_EMAIL, STAFF_PASSWORD, alpha)
            user_beta = self._staff_account(f"staff.beta.{suffix}@axon.local", None, beta)

        staff = str(user_alpha.id)
        staff_beta = str(user_beta.id)

        self.stdout.write(f"\nСозданы две организации: {alpha.name} и {beta.name}\n")

        dialog_alpha = uuid.uuid4()
        dialog_beta = uuid.uuid4()

        self._section("1. Журнал событий: обычная запись")
        with organization_scope(alpha.id):
            append(
                aggregate_type=AggregateType.DIALOG,
                aggregate_id=dialog_alpha,
                expected_version=0,
                events=[
                    NewEvent("dialog.opened", {"channel": "web"}, {"kind": "client"}),
                    NewEvent("message.received", {"text": "Здравствуйте"}, {"kind": "client"}),
                ],
            )
            version = current_version("dialog", dialog_alpha)
            self._check(version == 2, f"записано 2 события, версия агрегата = {version}")

        self._section("2. Чужой диалог не виден и не доступен на запись")
        with organization_scope(beta.id):
            seen = load("dialog", dialog_alpha)
            self._check(seen == [], f"чтение чужого диалога вернуло {len(seen)} событий")

            version_from_beta = current_version("dialog", dialog_alpha)
            self._check(
                version_from_beta == 0,
                f"версия чужого агрегата из другой компании = {version_from_beta} "
                f"(существование не раскрыто)",
            )

            append(
                aggregate_type=AggregateType.DIALOG,
                aggregate_id=dialog_alpha,
                expected_version=0,
                events=[NewEvent("dialog.opened", {}, {"kind": "client"})],
            )

        with organization_scope(alpha.id):
            after = current_version("dialog", dialog_alpha)
            self._check(
                after == 2,
                f"после попытки чужой записи версия у владельца осталась {after}",
            )

        self._section("3. Повтор события не создаёт второго действия")
        with organization_scope(alpha.id):
            try:
                append(
                    aggregate_type=AggregateType.DIALOG,
                    aggregate_id=dialog_alpha,
                    expected_version=1,
                    events=[NewEvent("message.received", {"text": "ещё раз"}, {})],
                )
                self._check(False, "повтор прошёл — это дефект")
            except VersionGap as exc:
                self._check(True, f"повтор отвергнут: {exc}")
            except ConcurrencyError as exc:
                self._check(True, f"повтор отвергнут: {exc}")

        self._section("4. Запись журнала нельзя изменить или удалить")
        with organization_scope(alpha.id):
            record = EventLog.objects.filter(aggregate_id=dialog_alpha).first()
            try:
                with transaction.atomic():
                    EventLog.objects.filter(pk=record.pk).update(event_type="подделка")
                self._check(False, "изменение прошло — это дефект")
            except NotImplementedError:
                self._check(True, "изменение отвергнуто набором записей")

            try:
                with transaction.atomic():
                    from django.db import connection

                    with connection.cursor() as cursor:
                        cursor.execute(
                            "UPDATE event_log SET event_type = 'подделка' WHERE id = %s",
                            [record.pk],
                        )
                self._check(False, "изменение напрямую в базе прошло — это дефект")
            except Exception as exc:  # noqa: BLE001 — показываем текст ошибки базы
                first_line = str(exc).strip().splitlines()[0]
                self._check(True, f"изменение напрямую в базе отвергнуто: {first_line}")

        self._section("5. Выборка без контекста организации падает громко")
        try:
            current_version("dialog", dialog_alpha)
            self._check(False, "выборка без контекста прошла — это дефект")
        except TenantContextMissing:
            self._check(True, "выборка без контекста организации отвергнута")

        self._section("6. Повышение доступа изнутри запроса невозможно")
        with organization_scope(alpha.id):
            try:
                with system_scope():
                    pass
                self._check(False, "system_scope внутри организации прошёл — это дефект")
            except RuntimeError as exc:
                self._check(True, f"отвергнуто: {str(exc).splitlines()[0]}")

        # Настоящая карточка клиента и настоящая опубликованная версия профиля:
        # обе ссылки агрегат диалога сверяет с организацией (ISO-06), и
        # случайные идентификаторы больше не проходят — ни тот ни другой
        # (журнал Р-24). Случайную версию профиля здесь отвергла сама проверка,
        # когда её включили: демонстрация показывала то, чего в базе нет.
        with organization_scope(alpha.id):
            profile_version = publish(hotel_testkit.profile(), catalog=registry).id
            client = Client.objects.create(full_name="Иванов Иван").id
            client_beta_id = None
        with organization_scope(beta.id):
            client_beta_id = Client.objects.create(full_name="Петров Пётр").id

        self._section("7. Агрегат диалога: переписка восстанавливается из журнала")
        with organization_scope(alpha.id):
            dialog = Dialog.new()
            try:
                Dialog.new().open(
                    client_id=client_beta_id,
                    profile_version_id=profile_version,
                    channel="web",
                )
                self._check(False, "диалог открыт с карточкой чужого клиента — это дефект")
            except UnknownReference as exc:
                self._check(True, f"чужая карточка клиента отклонена: {exc}")

            dialog.open(
                client_id=client, profile_version_id=profile_version, channel="web"
            )
            dialog.receive_message(text="Нужен номер на двоих с 20 декабря")
            dialog.send_assistant_message(text="Свободны стандарт и полулюкс")
            dialog.commit()

            restored = Dialog.load(dialog.id)
            self._check(
                restored.message_count == 2
                and restored.profile_version_id == str(profile_version),
                f"диалог восстановлен из журнала: сообщений {restored.message_count}, "
                f"версия профиля закреплена",
            )

        self._section("8. После перехвата сотрудником ассистент молчит (К-5 п. 3)")
        with organization_scope(alpha.id):
            dialog = Dialog.load(dialog.id)
            try:
                dialog.take_over(user_id=staff_beta)
                self._check(False, "диалог перехватил сотрудник чужой организации — это дефект")
            except UnknownReference as exc:
                self._check(True, f"перехват чужим сотрудником отклонён: {exc}")

            dialog = Dialog.load(dialog.id)
            dialog.take_over(user_id=staff)
            dialog.commit()

            dialog = Dialog.load(dialog.id)
            try:
                dialog.send_assistant_message(text="Забронировал!")
                self._check(False, "ассистент ответил после перехвата — это дефект")
            except DomainError as exc:
                self._check(True, f"ответ ассистента отклонён: {exc}")

            dialog.send_staff_message(text="Здравствуйте, я помогу", user_id=staff)
            dialog.commit()
            self._check(
                Dialog.load(dialog.id).message_count == 3,
                "сообщение сотрудника прошло",
            )

        self._section("9. Заявка: исправление клиента и фиксация полей (ADR-0014)")
        with organization_scope(alpha.id):
            request = Request.new()
            request.create(
                dialog_id=dialog.id,
                profile_version_id=profile_version,
                fields={"check_in": "2026-12-20", "nights": 3, "guests": 2},
            )
            request.commit()

            request = Request.load(request.id)
            changed = request.update_fields(values={"check_in": "2026-12-21"})
            request.commit()
            self._check(
                list(changed) == ["check_in"]
                and changed["check_in"] == {"from": "2026-12-20", "to": "2026-12-21"},
                f"исправление клиента записано как изменение: {changed['check_in']}",
            )

            request = Request.load(request.id)
            request.lock_fields(
                codes=["check_in", "nights"], operation_ref="BK-88"
            )
            request.commit()

            request = Request.load(request.id)
            try:
                request.update_fields(values={"check_in": "2026-12-25"})
                self._check(False, "правка зафиксированного поля прошла — это дефект")
            except DomainError as exc:
                self._check(True, f"правка после брони отклонена: {str(exc)[:80]}…")

            request.change_status(to=Status.IN_PROGRESS)
            request.commit()
            request = Request.load(request.id)
            try:
                request.change_status(to=Status.NEW)
                self._check(False, "обратный переход статуса прошёл — это дефект")
            except DomainError as exc:
                self._check(True, f"обратный переход отклонён: {str(exc)[:70]}…")

            history = [
                e.payload
                for e in load("request", request.id)
                if e.event_type == "request.status_changed"
            ]
            self._check(
                history == [{"from": "new", "to": "in_progress"}],
                f"история переходов — это выборка событий, а не вторая таблица: {history}",
            )

        self._section("10. Проекции обновляются сразу, без отдельного шага")
        with organization_scope(alpha.id):
            row = RequestListItem.objects.filter(aggregate_id=request.id).first()
            self._check(
                row is not None
                and row.status == Status.IN_PROGRESS
                and row.fields.get("check_in") == "2026-12-21",
                f"заявка в списке: №{row.number}, статус {row.status}, "
                f"дата {row.fields.get('check_in')}",
            )

            card = DialogListItem.objects.filter(aggregate_id=dialog.id).first()
            self._check(
                card is not None
                and card.message_count == 3
                and str(card.assigned_to_human) == str(staff),
                f"диалог в списке: сообщений {card.message_count}, "
                f"ведёт сотрудник",
            )

        with organization_scope(beta.id):
            self._check(
                RequestListItem.objects.filter(aggregate_id=request.id).count() == 0,
                "чужая заявка в списке другой компании не видна",
            )

        self._section("11. Пересборка из журнала даёт то же состояние (ADR-0005)")
        # Сравниваем только записи этого прогона: живые проекции построены для
        # его событий, а в журнале лежат ещё и события прошлых запусков команды.
        mine = [alpha.id, beta.id]

        def snapshot_requests():
            return {
                str(r.aggregate_id): (r.status, r.fields, str(r.assignee_id))
                for r in RequestListItem.objects.filter(organization_id__in=mine)
            }

        def snapshot_dialogs():
            return {
                str(d.aggregate_id): (
                    d.message_count,
                    str(d.assigned_to_human),
                    d.closed,
                )
                for d in DialogListItem.objects.filter(organization_id__in=mine)
            }

        with system_scope():
            before_requests = snapshot_requests()
            before_dialogs = snapshot_dialogs()
            result = rebuild()
            after_requests = snapshot_requests()
            after_dialogs = snapshot_dialogs()

        self._check(
            before_requests == after_requests,
            f"заявки совпали после пересборки ({len(after_requests)} шт.)",
        )
        self._check(
            before_dialogs == after_dialogs,
            f"диалоги совпали после пересборки ({len(after_dialogs)} шт.)",
        )
        self.stdout.write(
            f"     пересобрано из {result['событий']} событий журнала"
        )

        self._section("12. Два вида бизнеса обслуживаются одной сборкой (60.5)")
        # Ядро не знает ни одного адаптера: оно берёт из профиля строки «имя» и
        # «версия» и просит реестр. Поэтому ниже нет ни одной ветки «если
        # гостиница — то…»: обе предметные области проходят через один и тот же
        # вызов, и различает их только содержание профиля.
        #
        # Данные берутся из наборов самих адаптеров (`testkit`) — тех же, по
        # которым их проверяет контрактный набор. Это данные, а не логика, и
        # поставляются они вместе с адаптером нарочно: без них новую реализацию
        # нечем ни проверить, ни показать.
        self._check(
            len(registry.available()) >= 2,
            "в реестре адаптеров: "
            + ", ".join(f"{имя} {версия}" for имя, версия in registry.available()),
        )
        with organization_scope(beta.id):
            профиль_клуба = publish(sport_testkit.profile(), catalog=registry).id
            sport_testkit.seed()
        with organization_scope(alpha.id):
            hotel_testkit.seed()

        области = (
            (alpha, profile_version, hotel_testkit),
            (beta, профиль_клуба, sport_testkit),
        )
        for организация, версия, набор in области:
            документ = набор.profile()
            мета, строки_адаптера = документ["meta"], документ["adapter"]
            with organization_scope(организация.id):
                адаптер = registry.create(
                    строки_адаптера["name"], строки_адаптера["version"]
                )
                ctx = AdapterContext(
                    organization_id=str(организация.id),
                    profile_version_id=str(версия),
                    locale=мета["locale"],
                    timezone=мета["timezone"],
                    currency=мета["currency"],
                    request_id="smoke",
                )
                варианты = адаптер.search_offers(набор.build().query, ctx)
                расчёт = (
                    адаптер.quote(варианты[0].offer_id, {}, ctx) if варианты else None
                )
                self._check(
                    расчёт is not None and расчёт.total.amount_minor > 0,
                    f"{мета['name']} — адаптер {адаптер.name} {адаптер.version}: "
                    f"вариантов {len(варианты)}, итог расчёта "
                    f"{расчёт.total.amount_minor if расчёт else '—'} "
                    f"{расчёт.total.currency if расчёт else ''}",
                )
                if расчёт is not None:
                    # Расчёт цены наличия НЕ подтверждает (АИ-13) — это видно и
                    # в живой демонстрации, а не только в тестах.
                    self._check(
                        расчёт.availability_confirmed is False,
                        "расчёт наличия не подтверждает: «забронировано» можно "
                        "сказать только после успешной операции",
                    )

        self._section("13. Учётная запись для входа в API")
        email, password = STAFF_EMAIL, STAFF_PASSWORD
        self._check(
            user_alpha.check_password(password),
            f"сотрудник {email} готов (он же вёл диалог в разделе 8)",
        )
        self.stdout.write("")
        self.stdout.write(f"     почта:  {email}")
        self.stdout.write(f"     пароль: {password}")
        self.stdout.write("")
        self.stdout.write("     Вход — кавычки обязательны, в cmd знак & разрывает строку:")
        self.stdout.write(
            "     curl -c c.txt -X POST http://127.0.0.1:8000/api/auth/login"
            f' -d "email={email}&password={password}"'
        )
        self.stdout.write("     Список заявок:")
        self.stdout.write(
            '     curl -b c.txt "http://127.0.0.1:8000/api/requests?limit=5"'
        )

        self.stdout.write("")
        if self.failures:
            self.stdout.write(self.style.ERROR(f"Провалено проверок: {self.failures}"))
            raise SystemExit(1)
        self.stdout.write(self.style.SUCCESS("Все проверки пройдены"))

    @staticmethod
    def _staff_account(email: str, password: str | None, organization) -> User:
        """Сотрудник организации. Существующая запись переезжает, а не создаётся заново.

        Почта уникальна глобально (`USERNAME_FIELD`), поэтому повторный прогон не
        может создать второго такого пользователя — он переносит имеющегося в
        свежую организацию, чтобы в списках были данные этого прогона.
        """
        user = User.objects.filter(email=email).first()
        if user is None:
            return User.objects.create_user(
                email=email,
                password=password,
                organization=organization,
                role=User.Role.STAFF,
            )
        user.organization = organization
        if password is not None:
            user.set_password(password)
        user.save()
        return user

    def _section(self, title: str) -> None:
        self.stdout.write(f"\n{title}")

    def _check(self, condition: bool, message: str) -> None:
        if condition:
            self.stdout.write(self.style.SUCCESS(f"{OK} {message}"))
        else:
            self.failures += 1
            self.stdout.write(self.style.ERROR(f"{FAIL} {message}"))
