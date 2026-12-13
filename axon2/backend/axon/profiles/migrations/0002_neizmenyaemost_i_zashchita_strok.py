"""Неизменяемость версий профиля и построчная защита (К-2 п. 1, ADR-0023).

Версия профиля — снимок, на который ссылаются уже состоявшиеся диалоги и
заявки (АИ-6). Правка снимка означала бы переписывание истории разговоров,
которые людям обещаны, поэтому запрет стоит в базе, а не только в коде.

Отличие от журнала событий: там запрещено любое изменение строки, здесь —
изменение **содержания**. Статус меняться обязан: при публикации новой версии
прежняя переходит в архив. Поэтому триггер сравнивает старое и новое значение
конкретных колонок, а не отвергает всякий `UPDATE`.

Удаление запрещено целиком: архивная версия остаётся читаемой и исполняемой,
пока в ней есть хоть один живой диалог.

Триггер не срабатывает на `TRUNCATE` — это свойство PostgreSQL. Закрывает это
роль приложения, у которой нет такого права (ADR-0023).
"""

from django.db import migrations

from axon.core import rls

ТАБЛИЦЫ = ("profile_drafts", "profile_versions", "adapter_bindings")

ЗАПРЕТ = """
CREATE OR REPLACE FUNCTION profile_versions_forbid_change() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION
            'Версия профиля не удаляется (К-2 п. 1): на неё ссылаются диалоги и заявки'
            USING ERRCODE = 'restrict_violation';
    END IF;

    IF NEW.payload IS DISTINCT FROM OLD.payload
       OR NEW.checksum IS DISTINCT FROM OLD.checksum
       OR NEW.number IS DISTINCT FROM OLD.number
       OR NEW.schema_version IS DISTINCT FROM OLD.schema_version
       OR NEW.organization_id IS DISTINCT FROM OLD.organization_id
    THEN
        RAISE EXCEPTION
            'Содержание версии профиля неизменяемо (К-2 п. 1): новое содержание — это новая версия'
            USING ERRCODE = 'restrict_violation';
    END IF;

    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER profile_versions_no_content_change
    BEFORE UPDATE ON profile_versions
    FOR EACH ROW EXECUTE FUNCTION profile_versions_forbid_change();

CREATE TRIGGER profile_versions_no_delete
    BEFORE DELETE ON profile_versions
    FOR EACH ROW EXECUTE FUNCTION profile_versions_forbid_change();
"""

ОТМЕНА = """
DROP TRIGGER IF EXISTS profile_versions_no_content_change ON profile_versions;
DROP TRIGGER IF EXISTS profile_versions_no_delete ON profile_versions;
DROP FUNCTION IF EXISTS profile_versions_forbid_change();
"""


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
        ("profiles", "0001_initial"),
        # Права роли приложения на новые таблицы выдаются через
        # ALTER DEFAULT PRIVILEGES из этой миграции — но только если она уже
        # прошла.
        ("projections", "0002_rol_prilozheniya_i_zashchita_strok"),
    ]

    operations = [
        migrations.RunSQL(sql=ЗАПРЕТ, reverse_sql=ОТМЕНА),
        migrations.RunPython(включить, выключить),
    ]
