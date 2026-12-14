"""Ссылка хода на настройку: идентификатор вместо внешнего ключа (ADR-0025).

Источников настройки стало два: опубликованная версия и снимок черновика для
песочницы. Внешний ключ может указывать только на одну таблицу, поэтому ход по
снимку в базу не записывался вовсе — проверить черновик было нельзя в принципе.

**Колонка не меняется.** Внешний ключ Django уже хранил её под именем
`profile_version_id`, то есть в базе переименовывать нечего: снимается только
ограничение ссылочной целостности. Поэтому миграция разводит состояние и базу:
Django узнаёт о новом виде поля, база — лишь о снятом ограничении. Пересоздание
колонки стёрло бы ссылки уже прошедших ходов.

Чем держится целостность вместо ключа: ссылка сверяется с организацией при
постановке хода (ISO-06), а разыменование живёт в единственной функции, которая
отказывает, если настройки нет ни среди версий, ни среди снимков. Цена названа
честно — пропавшую настройку ловит теперь код, а не база.
"""

from django.db import migrations, models

СНЯТЬ_КЛЮЧИ = """
ALTER TABLE assistant_turns
    DROP CONSTRAINT IF EXISTS assistant_turns_profile_version_id_53762508_fk_profile_v;
ALTER TABLE turn_traces
    DROP CONSTRAINT IF EXISTS turn_traces_profile_version_id_ef7c0e8e_fk_profile_versions_id;
"""

#: Обратная сторона намеренно пуста: вернуть ключ можно только там, где все
#: ссылки указывают на версии, а в базе с проверенными черновиками это уже не
#: так. Откат миграции не должен падать на данных, которые сам же и разрешил.
ВЕРНУТЬ_КЛЮЧИ = ""


class Migration(migrations.Migration):
    dependencies = [
        ("assistant", "0004_zashchita_strok_proverok"),
        ("profiles", "0003_pesochnica"),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            state_operations=[
                migrations.RemoveField(
                    model_name="assistantturn", name="profile_version"
                ),
                migrations.AddField(
                    model_name="assistantturn",
                    name="profile_version_id",
                    field=models.UUIDField(default=None),
                    preserve_default=False,
                ),
                migrations.RemoveField(
                    model_name="turntrace", name="profile_version"
                ),
                migrations.AddField(
                    model_name="turntrace",
                    name="profile_version_id",
                    field=models.UUIDField(default=None),
                    preserve_default=False,
                ),
            ],
            database_operations=[
                migrations.RunSQL(sql=СНЯТЬ_КЛЮЧИ, reverse_sql=ВЕРНУТЬ_КЛЮЧИ),
            ],
        ),
    ]
