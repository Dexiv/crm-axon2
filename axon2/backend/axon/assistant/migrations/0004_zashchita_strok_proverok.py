"""Построчная защита таблиц попыток и проверок (ADR-0023, АИ-10).

Таблицы заведены позже остальных, и это единственная причина отдельной миграции.
Политику они получают ту же: отказ по умолчанию, условие из `axon.core.rls`.

Забыть политику у новой тенантной таблицы — самая дешёвая из возможных ошибок:
таблица выглядит защищённой, фильтр менеджера работает, а прямой курсор и сборка
связанных объектов отдают чужие строки.
"""

from django.db import migrations

from axon.core import rls

ТАБЛИЦЫ = ("assistant_turn_attempts", "verification_records")


def включить(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        for таблица in ТАБЛИЦЫ:
            rls.enable(cursor, таблица, permit_unset=False)


def выключить(apps, schema_editor):
    with schema_editor.connection.cursor() as cursor:
        for таблица in ТАБЛИЦЫ:
            rls.disable(cursor, таблица)


class Migration(migrations.Migration):
    dependencies = [
        ("assistant", "0003_assistantturnattempt_verificationrecord"),
    ]

    operations = [migrations.RunPython(включить, выключить)]
