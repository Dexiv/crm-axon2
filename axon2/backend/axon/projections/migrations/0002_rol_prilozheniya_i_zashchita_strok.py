"""Роль приложения без прав суперпользователя и построчная защита тенантов.

Закрывает два расхождения, найденных тестами изоляции (журнал: Р-25).

1. **К-11 п. 1** требует запретить изменение журнала «правами базы». Приложение
   подключалось суперпользователем, которому доступны `UPDATE`, `DELETE` и
   `TRUNCATE`. Триггер ловит первые два, но `TRUNCATE` действует на уровне таблицы,
   и строковый триггер его не видит: журнал всех организаций стирался одной
   командой. Отдельная роль без этих прав — единственная неподделываемая преграда,
   потому что вернуть себе право роль не может: таблицей она не владеет.

2. **Обход фильтра организации по первичному ключу.** `save()` существующей строки,
   `delete()` экземпляра, `refresh_from_db()` и `bulk_create(update_conflicts=True)`
   идут через `_base_manager`, который не фильтрует. Политики построчной защиты
   (RLS) сравнивают организацию строки с настройкой подключения, поэтому работают на
   любом пути, включая `all_objects`, `raw()` и прямой курсор.

`FORCE ROW LEVEL SECURITY` обязателен: без него владелец таблицы политике не
подчиняется, а тестовую и учебную базу создаёт и наполняет как раз владелец.

Политика устроена как отказ по умолчанию: если настройка подключения не выставлена,
`current_setting(..., true)` возвращает `NULL`, сравнение даёт `NULL`, и строка не
видна. Забытый контекст организации приводит к пустому результату, а не к чужим
данным.

Политик две, и разница между ними существенна.

* **Данные тенанта** (`event_log`, проекции) — отказ по умолчанию. Нет настройки
  подключения, нет и строк.
* **Справочники** (`organizations`, `users`) — отказ, только когда настройка есть.
  Иначе закрылся бы вход в систему: учётная запись и организация читаются до того,
  как контекст тенанта установлен, — именно из них он и берётся. Зато внутри
  организации справочники сужаются до своей, и будущий выбор ответственного не
  покажет сотрудников чужой компании.

Из отказа по умолчанию следует неочевидное: сборщик связанных объектов Django ходит
через `_base_manager`, то есть мимо фильтра приложения, но не мимо политики базы. Вне
контекста организации он не увидел бы строк проекций, и `Organization.delete()` снёс
бы организацию молча, оставив их сиротами. Поэтому `Organization.delete()` переопределён
и входит в системный контекст — см. `axon/organizations/models.py`.
"""

from django.db import migrations

# Данные тенанта: отказ по умолчанию.
TENANT_TABLES = ("event_log", "proj_request_list", "proj_dialog_list")

# Справочники: имя таблицы и колонка, по которой сверяется организация.
DIRECTORY_TABLES = (("organizations", "id"), ("users", "organization_id"))

POLICY = "tenant_isolation"

ORGANIZATION = "current_setting('axon.organization_id', true)"
SYSTEM = "current_setting('axon.scope', true) = 'system'"
# Настройка не выставлена: ни разу за сеанс (NULL) либо выставлена пустой.
UNSET = f"coalesce({ORGANIZATION}, '') = ''"


def _predicate(column: str, *, permit_unset: bool) -> str:
    """Условие политики.

    Порядок слагаемых повторяет порядок проверки в `axon.core.tenancy`: организация
    важнее системной области. Разойдись эти порядки, фильтр приложения и политика
    базы отвечали бы на один вопрос по-разному.
    """
    parts = [SYSTEM, f"{column}::text = {ORGANIZATION}"]
    if permit_unset:
        parts.insert(0, UNSET)
    return "(" + "\n    OR ".join(parts) + ")"


def _create_policy(cursor, table: str, column: str, *, permit_unset: bool) -> None:
    predicate = _predicate(column, permit_unset=permit_unset)
    cursor.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    # Без FORCE владелец таблицы политике не подчиняется, а учебную и тестовую базу
    # наполняет как раз владелец: защита проверялась бы не в той конфигурации.
    cursor.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    cursor.execute(f"DROP POLICY IF EXISTS {POLICY} ON {table}")
    cursor.execute(
        f"CREATE POLICY {POLICY} ON {table} "
        f"USING {predicate} WITH CHECK {predicate}"
    )


def _enable_rls(cursor) -> None:
    for table in TENANT_TABLES:
        _create_policy(cursor, table, "organization_id", permit_unset=False)
    for table, column in DIRECTORY_TABLES:
        _create_policy(cursor, table, column, permit_unset=True)


def _disable_rls(cursor) -> None:
    for table in TENANT_TABLES + tuple(t for t, _ in DIRECTORY_TABLES):
        cursor.execute(f"DROP POLICY IF EXISTS {POLICY} ON {table}")
        cursor.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
        cursor.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")


def _app_role_password() -> str:
    """Пароль роли приложения.

    Берётся из окружения. Значение по умолчанию годится только для учебного стенда и
    совпадает с остальными значениями по умолчанию в `docker-compose.yml`; на боевом
    сервере переменная обязательна, об этом сказано в `deploy/README`.
    """
    import os

    return os.environ.get("AXON_DB_PASSWORD") or "axon_app"


def _create_role(cursor, name: str) -> None:
    cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", [name])
    if cursor.fetchone() is None:
        cursor.execute(
            f"CREATE ROLE {name} LOGIN NOSUPERUSER NOBYPASSRLS "
            f"NOCREATEDB NOCREATEROLE NOINHERIT"
        )
    else:
        # Роль живёт в кластере, а не в базе: после пересоздания базы она остаётся.
        # Приводим её к нужному виду, а не падаем.
        cursor.execute(
            f"ALTER ROLE {name} LOGIN NOSUPERUSER NOBYPASSRLS "
            f"NOCREATEDB NOCREATEROLE"
        )
    # Пароль подставляет сама база через `format('%L')`: склеивать его в строку
    # запроса в Python нельзя, а параметром в DDL его передать невозможно.
    # Знаки процента удвоены: иначе драйвер принимает `%I` за своё место подстановки.
    cursor.execute(
        "SELECT format('ALTER ROLE %%I PASSWORD %%L', %s, %s)",
        [name, _app_role_password()],
    )
    cursor.execute(cursor.fetchone()[0])


def _grant(cursor, name: str) -> None:
    cursor.execute(f"GRANT USAGE ON SCHEMA public TO {name}")
    cursor.execute(
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO {name}"
    )
    cursor.execute(f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO {name}")

    # Журнал только дописывается (К-11 п. 1). Право на изменение отбирается здесь,
    # а не оставляется на триггер: триггер не видит `TRUNCATE`.
    cursor.execute(f"REVOKE ALL ON TABLE event_log FROM {name}")
    cursor.execute(f"GRANT SELECT, INSERT ON TABLE event_log TO {name}")

    # Таблицы будущих миграций должны получать права сами, иначе каждая новая
    # миграция ломала бы работающее приложение, и это заметили бы только в бою.
    cursor.execute(
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        f"GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO {name}"
    )
    cursor.execute(
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        f"GRANT USAGE, SELECT ON SEQUENCES TO {name}"
    )


def _revoke(cursor, name: str) -> None:
    cursor.execute(
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        f"REVOKE SELECT, INSERT, UPDATE, DELETE ON TABLES FROM {name}"
    )
    cursor.execute(
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        f"REVOKE USAGE, SELECT ON SEQUENCES FROM {name}"
    )
    cursor.execute(f"REVOKE ALL ON ALL TABLES IN SCHEMA public FROM {name}")
    cursor.execute(f"REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM {name}")
    cursor.execute(f"REVOKE ALL ON SCHEMA public FROM {name}")


def apply(apps, schema_editor):
    name = schema_editor.connection.settings_dict.get("AXON_APP_ROLE") or "axon_app"
    with schema_editor.connection.cursor() as cursor:
        _create_role(cursor, name)
        _grant(cursor, name)
        _enable_rls(cursor)


def undo(apps, schema_editor):
    """Откат снимает политики и права, но роль не удаляет.

    Роль может быть указана в настройках работающего стенда, и её исчезновение
    выглядело бы как отказ базы. Удаление роли — отдельное решение администратора.
    """
    name = schema_editor.connection.settings_dict.get("AXON_APP_ROLE") or "axon_app"
    with schema_editor.connection.cursor() as cursor:
        _disable_rls(cursor)
        _revoke(cursor, name)


class Migration(migrations.Migration):
    dependencies = [
        ("projections", "0001_initial"),
        ("events", "0003_event_log_immutable"),
        ("organizations", "0001_initial"),
    ]

    operations = [migrations.RunPython(apply, undo)]
