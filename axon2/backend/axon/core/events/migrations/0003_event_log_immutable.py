"""Неизменяемость журнала событий на уровне базы (К-11 п. 1).

Запрет в коде модели ловит нарушение в тестах. Запрет в базе ловит его всегда,
включая прямой доступ через консоль и ошибку в миграции.

Что сознательно НЕ сделано на этом гейте: отзыв прав `UPDATE`, `DELETE`,
`TRUNCATE` у роли приложения. Причина практическая — `TRUNCATE` нужен самим
тестам (сброс базы между прогонами) и восстановлению снимка перед независимым
прогоном испытаний по ТЗ 6.1. Правильное решение — отдельная привилегированная
роль для сброса, и оно относится к задаче R7 по ролям базы. До тех пор триггер
закрывает главное: случайную правку или удаление из кода приложения.

Триггер на удаление не срабатывает на `TRUNCATE` — это известное свойство
PostgreSQL, и поэтому отзыв прав остаётся обязательным пунктом перед испытаниями,
а не необязательным украшением.

**Дополнено 09.12.2026.** Отзыв прав сделан: ADR-0023 завёл отдельную роль
приложения без прав суперпользователя, у которой на журнале есть только `SELECT`
и `INSERT`. Текст выше оставлен как есть — он описывает состояние на момент этой
миграции, и переписывать его значило бы задним числом изобразить, будто решение
было принято раньше, чем принято.
"""

from django.db import migrations

FORBID = """
CREATE OR REPLACE FUNCTION event_log_forbid_change() RETURNS trigger AS $$
BEGIN
    RAISE EXCEPTION
        'Журнал событий только дописывается (К-11 п. 1): операция % запрещена',
        TG_OP
        USING ERRCODE = 'restrict_violation';
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER event_log_no_update
    BEFORE UPDATE ON event_log
    FOR EACH ROW EXECUTE FUNCTION event_log_forbid_change();

CREATE TRIGGER event_log_no_delete
    BEFORE DELETE ON event_log
    FOR EACH ROW EXECUTE FUNCTION event_log_forbid_change();
"""

UNDO = """
DROP TRIGGER IF EXISTS event_log_no_update ON event_log;
DROP TRIGGER IF EXISTS event_log_no_delete ON event_log;
DROP FUNCTION IF EXISTS event_log_forbid_change();
"""


class Migration(migrations.Migration):
    dependencies = [("events", "0002_initial")]

    operations = [migrations.RunSQL(sql=FORBID, reverse_sql=UNDO)]
