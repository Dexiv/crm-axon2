"""Построчная защита новых тенантных таблиц (ADR-0023).

Отдельной миграцией, а не правкой `0001`: `0001` уже применена на стенде, а
менять применённую миграцию значит получить базы, собранные по разному коду с
одинаковой отметкой о применении.

Обязательство включать защиту на каждой новой тенантной таблице теперь не
держится на памяти: его проверяет тест
`tests/test_orm.py::…o18`, который сам находит таблицы с колонкой
`organization_id` и требует у каждой включённой политики.

Все три таблицы — данные тенанта, поэтому отказ по умолчанию. Справочной
политики (пускать запрос без контекста) здесь нет: карточка клиента и сессия
веб-чата читаются только внутри организации. Организацию для сессии даёт
публичный ключ виджета, и контекст устанавливается до чтения самой сессии.
"""

from django.db import migrations

from axon.core import rls

TABLES = ("clients", "client_contacts", "client_sessions")


def apply(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        for table in TABLES:
            rls.enable(cursor, table, permit_unset=False)


def undo(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        for table in TABLES:
            rls.disable(cursor, table)


class Migration(migrations.Migration):
    dependencies = [
        ("clients", "0001_initial"),
        # Роль приложения и права на новые таблицы: `ALTER DEFAULT PRIVILEGES`
        # из той миграции выдаёт их автоматически, но только если она уже прошла.
        ("projections", "0002_rol_prilozheniya_i_zashchita_strok"),
    ]

    operations = [migrations.RunPython(apply, undo)]
