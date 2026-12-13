"""Построчная защита таблиц адаптера размещения (ADR-0023, АИ-10).

Таблицы адаптера тенантные, значит им нужна та же защита, что и остальным
данным организации. Фильтр в менеджере закрывает обычный путь — выборку из кода,
но не прямой курсор, не `raw()` и не сборку связанных объектов, которая идёт
мимо фильтра. Политика базы закрывает их все.

Отказ по умолчанию: нет настройки подключения — нет и строк. Забытый контекст
организации даёт пустой результат, а не чужие данные.

Условие политики берётся из `axon.core.rls`, а не пишется здесь: скопированное
условие разошлось бы с остальными таблицами на первой же правке, и расхождение
было бы тихим — одна таблица защищена, другая нет, а выглядят одинаково.
"""

from django.db import migrations

from axon.core import rls

ТАБЛИЦЫ = ("hotel_rates", "hotel_inventory", "hotel_bookings")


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
        ("hotel", "0001_initial"),
        # Роль приложения и права на новые таблицы появляются там.
        ("projections", "0002_rol_prilozheniya_i_zashchita_strok"),
    ]

    operations = [migrations.RunPython(включить, выключить)]
