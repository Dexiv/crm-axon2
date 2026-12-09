"""Подключение к PostgreSQL, сообщающее базе текущего тенанта (АИ-10, К-11 п. 1).

Зачем это нужно. Фильтр по организации в менеджере Django защищает только те пути,
которые через менеджер проходят. Мимо него идут `save()` существующей строки,
`delete()` экземпляра, `refresh_from_db()` и выборка связанных объектов: Django
выполняет их через `_base_manager`, который по требованию фреймворка не фильтрует —
иначе сломались бы проверки `PROTECT`. Все эти пути работают по первичному ключу,
поэтому объект, собранный с чужим первичным ключом, читал, перезаписывал и удалял
чужую строку. Это измерено тестами `backend/tests/test_orm.py`.

Решение — вторая ступень в самой базе: политики построчной защиты (RLS) сравнивают
`organization_id` строки с настройкой `axon.organization_id` текущего подключения.
База не знает про менеджеры Django, поэтому ступень срабатывает на любом пути, включая
`all_objects`, `raw()` и прямой курсор.

Этот модуль — то место, где настройка подключения приводится в соответствие с
контекстом организации. Значение берётся из `axon.core.tenancy`, то есть из того же
источника, что и фильтр менеджера: два источника правды разошлись бы.

Чего эта ступень НЕ даёт, и это важно не переоценивать: роль приложения может сама
выполнить `SET axon.organization_id` — пользовательские настройки доступны любой роли.
Защита рассчитана на ошибку в коде, а не на исполнение произвольного SQL. Единственная
неподделываемая часть — права роли: отобранные `UPDATE`, `DELETE` и `TRUNCATE` на
журнале роль вернуть себе не может, потому что не владеет таблицей и не суперпользователь.

Настройка выставляется лениво, при создании курсора, а не при входе в
`organization_scope`. Так код, не обращающийся к базе, не открывает подключение, а
обработчик с десятком запросов платит за настройку один раз: применённое значение
кешируется на подключении.
"""

from __future__ import annotations

from django.db.backends.postgresql import base as postgresql

# `axon.core.tenancy` импортируется не здесь, а внутри `_desired_setting`, и это
# вынужденно: Django загружает движок базы раньше приложений, а `tenancy` объявляет
# модель, для чего ему уже нужно подключение. Импорт на уровне модуля даёт круговую
# зависимость и отказ при запуске. Повторный импорт внутри функции стоит поиска в
# кеше модулей, то есть ничего.

# Имена настроек подключения. Префикс обязателен: PostgreSQL принимает
# пользовательские настройки только в виде «префикс.имя».
ORGANIZATION_SETTING = "axon.organization_id"
SCOPE_SETTING = "axon.scope"

# Значение `axon.scope`, разрешающее работу поверх всех организаций. Соответствует
# `system_scope()` и используется перестроением проекций и обслуживающими задачами.
SYSTEM_SCOPE = "system"

# Ничего не выставлено: политика не находит совпадения и не отдаёт ни одной строки.
# Отказ по умолчанию — осознанный выбор: забытый контекст обязан приводить к пустоте
# и громкой ошибке, а не к чужим данным.
NOTHING = ("", "")


def _desired_setting() -> tuple[str, str]:
    """Пара «область, организация», которую надо выставить подключению.

    Порядок проверки повторяет `axon.core.tenancy`: организация важнее системной
    области. Внутри `system_scope()` можно войти в организацию, и тогда работать надо
    именно в ней — так обходит организации по одной сторожевая задача очереди
    (ADR-0001). Разойдись этот порядок с порядком в менеджере, фильтр приложения и
    политика базы отвечали бы на один вопрос по-разному.
    """
    from axon.core.tenancy import get_current_organization_id, in_system_scope

    organization_id = get_current_organization_id()
    if organization_id is not None:
        return ("", str(organization_id))
    if in_system_scope():
        return (SYSTEM_SCOPE, "")
    return NOTHING


class DatabaseWrapper(postgresql.DatabaseWrapper):
    """Подключение, синхронизирующее настройки тенанта перед работой курсора."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        # Что уже выставлено на этом подключении. Нужно, чтобы не ходить в базу
        # лишний раз: у обработчика запроса организация за время работы не меняется.
        self._applied_tenant: tuple[str, str] | None = None

    # — сброс кеша —
    #
    # `set_config(..., is_local => false)` действует на сеанс, но подчиняется
    # транзакции: при откате значение возвращается прежнее. Кеш, не знающий об
    # откате, считал бы настройку выставленной, когда её уже нет. Поэтому кеш
    # сбрасывается на каждой границе транзакции. Худшее следствие ошибки здесь —
    # лишний запрос `set_config`, а не чужие данные.

    def _forget_tenant(self) -> None:
        self._applied_tenant = None

    def init_connection_state(self) -> None:
        super().init_connection_state()
        self._forget_tenant()

    def commit(self) -> None:
        super().commit()
        self._forget_tenant()

    def rollback(self) -> None:
        super().rollback()
        self._forget_tenant()

    def savepoint_rollback(self, sid) -> None:
        super().savepoint_rollback(sid)
        self._forget_tenant()

    def close(self) -> None:
        super().close()
        self._forget_tenant()

    # — синхронизация —

    def create_cursor(self, name=None):
        self._sync_tenant()
        return super().create_cursor(name)

    def _sync_tenant(self) -> None:
        desired = _desired_setting()
        if desired == self._applied_tenant:
            return
        scope, organization_id = desired
        # Курсор берётся у драйвера напрямую, а не через `self.cursor()`: иначе
        # синхронизация вызвала бы саму себя через `create_cursor`.
        with self.connection.cursor() as cursor:
            cursor.execute(
                "SELECT set_config(%s, %s, false), set_config(%s, %s, false)",
                (SCOPE_SETTING, scope, ORGANIZATION_SETTING, organization_id),
            )
        self._applied_tenant = desired
