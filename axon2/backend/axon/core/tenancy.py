"""Изоляция тенантов (АИ-10, К-10, ADR-0021).

Живёт в ядре, а не в `infra`: от `TenantModel` наследуются агрегаты диалога и заявки,
а воркеры входят в `organization_scope`. По матрице зависимостей ADR-0005 ни ядро, ни
воркеры не могут импортировать `infra`, поэтому место модуля — здесь. Использование
`django.db` в этом пакете разрешено ADR-0022: это хранимое состояние, а не алгоритм.

Главная мысль: принадлежность организации обеспечивается способом получения данных.
Объект запрашивается уже с фильтром по организации, поэтому чужой не находится, и `404`
возвращается раньше, чем дело дойдёт до прав роли (К-10, шаги 2 и 3 нельзя менять
местами).

ЧЕГО ЭТОТ МОДУЛЬ НЕ ДЕЛАЕТ — важно понимать границу. Каждый пункт закреплён красным
тестом в `backend/tests/test_orm.py`, то есть это не предположения, а измеренное:

* не защищает обходы через `_base_manager`. Этот менеджер по требованию Django не
  фильтрует — иначе сломались бы проверки `PROTECT` и выборка связанных объектов, —
  а через него идут `save()` существующей строки, `delete()` экземпляра и
  `refresh_from_db()`. Все три работают по первичному ключу, поэтому объект,
  собранный с чужим `pk` и своей организацией, захватывает, удаляет или читает чужую
  строку. Проверка в `save()` ниже смотрит только на поле объекта и этого не ловит.
  Закрывается защитой строк на уровне базы (RLS), а не кодом модуля;
* не защищает прямую связь (`message.dialog`), `select_related`, `prefetch_related`
  по прямому ключу и соединения внутри `filter`. От этого должны защищать составные
  внешние ключи в базе
  (`FOREIGN KEY (organization_id, dialog_id) REFERENCES dialogs (organization_id, id)`).
  На сегодня таких ключей нет, потому что нет и самих тенантных связей: все ссылки
  между агрегатами хранятся голыми UUID. `UniqueConstraint` ниже — только цель для
  будущих ключей, сама по себе она ничего не запрещает. Обязательство завести ключ
  вместе с первой связью записано в журнал расхождений;
* не проверяет ссылки при записи — это проверка уровня агрегата, а не менеджера.
  Она живёт в `axon/core/references.py`: диалог, сотрудник и карточка клиента
  сверяются с организацией, версия профиля ещё нет (журнал Р-24);
* не защищает `raw()`, прямой курсор и `extra()`. Линтер АИ-10 их НЕ проверяет —
  он следит только за обращениями к `all_objects` и за чтением организации из
  запроса. От `raw()` и прямого курсора защищают политики построчной защиты базы
  (ADR-0023), и это проверено тестом `test_orm.py::…o14`.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator

from django.core.exceptions import ValidationError
from django.db import models

_current_organization_id: ContextVar[str | None] = ContextVar(
    "current_organization_id", default=None
)
_system_scope: ContextVar[bool] = ContextVar("system_scope", default=False)


class TenantContextMissing(RuntimeError):
    """Выборка тенантных данных вне контекста организации.

    Ошибка программиста, а не пользователя: обработчик или задача не установили
    контекст. Падаем громко, вместо того чтобы тихо отдать чужие данные.
    """


class TenantMismatch(ValidationError):
    """Попытка записать объект в организацию, отличную от контекста."""


class TenantIsolationViolation(RuntimeError):
    """Попытка расширить доступ до чужой организации или до всех сразу.

    Отдельный класс, а не голый `RuntimeError`, по одной причине: код, который
    ловит сбои пачкой (`except Exception`), обязан иметь возможность пропустить
    **это** исключение наружу. Нарушение изоляции — ошибка в коде, а не
    временная неполадка; превращённое в обычный отказ, оно выглядит как
    «источник недоступен», и ни в одном журнале его потом не найти.

    Наследуется от `RuntimeError`, чтобы уже написанные обработчики и тесты,
    ожидающие `RuntimeError`, продолжали работать.
    """


def get_current_organization_id() -> str | None:
    return _current_organization_id.get()


def require_current_organization_id() -> str:
    organization_id = _current_organization_id.get()
    if organization_id is None:
        raise TenantContextMissing("Контекст организации не установлен")
    return organization_id


@contextmanager
def organization_scope(organization_id: str) -> Iterator[None]:
    """Выполнить блок в контексте организации.

    Переход в другую организацию изнутри уже установленного контекста запрещён: это
    то же повышение доступа, что и `system_scope()` внутри организации, только через
    другой вход. Запрещать надо оба, иначе закрытая дверь ничего не значит.

    Повторный вход в ту же организацию разрешён: он ничего не меняет, а встречается
    при обёртывании потокового ответа.

    Вход в организацию внутри `system_scope()` разрешён и сужает выборку до неё —
    так работает сторожевая задача очереди (ADR-0001), обходящая организации по одной.
    """
    if organization_id is None or str(organization_id).strip() == "":
        # Пустая строка — это не «организация по умолчанию», а забытый аргумент:
        # так выглядит задача очереди, поставленная кодом, который не передал
        # организацию. Без этой проверки пустое значение доходило до выборки и
        # падало там разбором UUID — то есть ошибкой о форме идентификатора
        # вместо ошибки о пропущенном контексте (найдено набором ISO-17).
        raise ValueError("organization_scope требует идентификатор организации")
    organization_id = str(organization_id)
    current = _current_organization_id.get()
    if current is not None and current != organization_id:
        raise TenantIsolationViolation(
            f"organization_scope({organization_id}) недопустим внутри контекста "
            f"организации {current}: это повышение доступа до чужого тенанта"
        )
    token = _current_organization_id.set(organization_id)
    try:
        yield
    finally:
        _current_organization_id.reset(token)


@contextmanager
def system_scope() -> Iterator[None]:
    """Единственный разрешённый обход фильтра по тенанту.

    Только для работы поверх всех организаций: миграции, резервное копирование,
    генератор тестовых данных, сторожевая задача очереди (ADR-0001).

    Внутри контекста организации запрещён: иначе любой код в слое представления мог бы
    повысить себе доступ до всех тенантов, и единственной преградой оставался бы линтер.
    Легитимные случаи контекста организации не имеют, поэтому запрет им не мешает.
    """
    if _current_organization_id.get() is not None:
        raise TenantIsolationViolation(
            "system_scope() недопустим внутри контекста организации: "
            "это повышение доступа до всех тенантов"
        )
    token = _system_scope.set(True)
    try:
        yield
    finally:
        _system_scope.reset(token)


def in_system_scope() -> bool:
    return _system_scope.get()


def organization_id_for_write() -> str | None:
    """Организация, в которую пишется объект, либо `None` в системном контексте.

    Порядок проверки важен и обратен привычному: сначала организация, потом система.
    Внутри `system_scope()` можно войти в организацию, и тогда писать надо именно в
    неё. Проверка «система раньше организации» означала бы, что сторожевая задача
    очереди, обходящая организации по одной, пишет обезличенно.
    """
    organization_id = _current_organization_id.get()
    if organization_id is not None:
        return organization_id
    if _system_scope.get():
        return None
    raise TenantContextMissing(
        "Запись тенантного объекта вне контекста организации. "
        "Установите organization_scope() или system_scope()."
    )


class TenantQuerySet(models.QuerySet):
    def for_current_tenant(self) -> "TenantQuerySet":
        # Организация проверяется раньше системного контекста по той же причине,
        # что и в organization_id_for_write: вход в организацию внутри system_scope()
        # обязан сузить выборку до неё. Иначе сторожевая задача очереди, которая
        # идёт по организациям по одной, на каждом шаге получала бы данные всех.
        organization_id = _current_organization_id.get()
        if organization_id is not None:
            return self.filter(organization_id=organization_id)
        if _system_scope.get():
            return self
        raise TenantContextMissing(
            f"Выборка {self.model.__name__} вне контекста организации. "
            f"Установите organization_scope() или system_scope()."
        )

    def _guard_write(self, organization_id) -> None:
        current = organization_id_for_write()
        if current is None:
            return
        if organization_id is not None and str(organization_id) != current:
            raise TenantMismatch(
                "Запись в чужую организацию запрещена: "
                f"контекст {current}, объект {organization_id}"
            )

    def update(self, **kwargs):
        if "organization" in kwargs or "organization_id" in kwargs:
            raise TenantMismatch("Смена организации у существующего объекта запрещена")
        return super().update(**kwargs)

    def bulk_create(self, objs, *args, **kwargs):
        objs = list(objs)
        for obj in objs:
            self._guard_write(getattr(obj, "organization_id", None))
            if obj.organization_id is None:
                obj.organization_id = organization_id_for_write()
        return super().bulk_create(objs, *args, **kwargs)


class TenantManager(models.Manager.from_queryset(TenantQuerySet)):
    """Менеджер по умолчанию: `get_queryset` уже отфильтрован (АИ-10)."""

    def get_queryset(self) -> TenantQuerySet:
        return super().get_queryset().for_current_tenant()


class AllObjectsManager(models.Manager.from_queryset(TenantQuerySet)):
    """Менеджер без фильтра. Обращение вне `infra` и миграций ловит линтер АИ-10."""


class TenantModel(models.Model):
    """Базовая модель тенантной сущности."""

    organization = models.ForeignKey(
        "organizations.Organization",
        on_delete=models.PROTECT,
        related_name="+",
        # Не редактируется формами, админкой и сериализаторами DRF: иначе клиент
        # смог бы прислать чужой идентификатор организации в теле запроса, а это
        # прямое нарушение АИ-10.
        editable=False,
    )

    objects = TenantManager()
    all_objects = AllObjectsManager()

    class Meta:
        abstract = True
        base_manager_name = "all_objects"
        default_manager_name = "objects"
        constraints = [
            # Цель для составного внешнего ключа из связанных таблиц. Сама по себе
            # ничего не запрещает — запрет создаёт миграция через RunSQL.
            models.UniqueConstraint(
                fields=["organization", "id"],
                name="%(app_label)s_%(class)s_org_id_uq",
            )
        ]

    def save(self, *args, **kwargs):
        current = organization_id_for_write()
        if current is None:
            return super().save(*args, **kwargs)
        if self.organization_id is None:
            self.organization_id = current
        elif str(self.organization_id) != current:
            raise TenantMismatch(
                "Запись в чужую организацию запрещена: "
                f"контекст {current}, объект {self.organization_id}"
            )
        return super().save(*args, **kwargs)
