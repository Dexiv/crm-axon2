"""SQL политик построчной защиты тенантных таблиц (ADR-0023).

Вынесено из миграции, потому что миграций теперь больше одной: каждая новая
тенантная таблица получает политику, и условие в них обязано быть одним и тем же.
Скопированное условие расходится с первой же правкой, и расхождение будет тихим —
одна таблица защищена, другая нет, и обе выглядят защищёнными.

Живёт в ядре: ядро — нижний слой, поэтому модуль доступен миграциям любого
приложения, не нарушая матрицу зависимостей ADR-0005.

Политик две, и разница существенна:

* **данные тенанта** — отказ по умолчанию. Нет настройки подключения, нет и строк;
* **справочники** — отказ, только когда настройка есть. Иначе закрылся бы вход:
  учётная запись и организация читаются до того, как контекст установлен, — из них
  он и берётся.

Какой таблице какая политика — решает не этот модуль, а вызывающая миграция: это
решение предметное, а не техническое.
"""

from __future__ import annotations

POLICY = "tenant_isolation"

ORGANIZATION = "current_setting('axon.organization_id', true)"
SYSTEM = "current_setting('axon.scope', true) = 'system'"
# Настройка не выставлена: ни разу за сеанс (NULL) либо выставлена пустой.
UNSET = f"coalesce({ORGANIZATION}, '') = ''"


def predicate(column: str, *, permit_unset: bool) -> str:
    """Условие политики.

    Порядок слагаемых повторяет порядок проверки в `axon.core.tenancy`:
    организация важнее системной области. Разойдись эти порядки, фильтр
    приложения и политика базы отвечали бы на один вопрос по-разному.
    """
    parts = [SYSTEM, f"{column}::text = {ORGANIZATION}"]
    if permit_unset:
        parts.insert(0, UNSET)
    return "(" + "\n    OR ".join(parts) + ")"


def enable(cursor, table: str, column: str = "organization_id", *, permit_unset: bool = False) -> None:
    """Включить защиту строк и создать политику на таблице."""
    condition = predicate(column, permit_unset=permit_unset)
    cursor.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    # Без FORCE владелец таблицы политике не подчиняется, а учебную и тестовую
    # базу наполняет как раз владелец: защита проверялась бы не в той
    # конфигурации, в которой работает приложение.
    cursor.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    cursor.execute(f"DROP POLICY IF EXISTS {POLICY} ON {table}")
    cursor.execute(
        f"CREATE POLICY {POLICY} ON {table} "
        f"USING {condition} WITH CHECK {condition}"
    )


def disable(cursor, table: str) -> None:
    cursor.execute(f"DROP POLICY IF EXISTS {POLICY} ON {table}")
    cursor.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    cursor.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")
