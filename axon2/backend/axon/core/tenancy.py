"""Изоляция тенантов (АИ-10, К-10, ADR-0021).

Живёт в ядре, а не в `infra`: от `TenantModel` наследуются агрегаты диалога и заявки,
а воркеры входят в `organization_scope`. По матрице зависимостей ADR-0005 ни ядро, ни
воркеры не могут импортировать `infra`, поэтому место модуля — здесь. Использование
`django.db` в этом пакете разрешено ADR-0022: это хранимое состояние, а не алгоритм.

Главная мысль: принадлежность организации обеспечивается способом получения данных.
Объект запрашивается уже с фильтром по организации, поэтому чужой не находится, и `404`
возвращается раньше, чем дело дойдёт до прав роли (К-10, шаги 2 и 3 нельзя менять
местами).

ЧЕГО ЭТОТ МОДУЛЬ НЕ ДЕЛАЕТ — важно понимать границу:

* не защищает обходы через `_base_manager`: прямая связь (`message.dialog`),
  `select_related`, `prefetch_related` по прямому ключу и соединения внутри `filter`
  менеджер не применяют. От этого защищают составные внешние ключи в базе
  (`FOREIGN KEY (organization_id, dialog_id) REFERENCES dialogs (organization_id, id)`),
  которые создаются миграцией через `RunSQL`. `UniqueConstraint` ниже — только цель для
  них: сама по себе она ничего не запрещает;
* не защищает `raw()`, прямой курсор и `extra()` — это ловит линтер инварианта АИ-10.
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


def get_current_organization_id() -> str | None:
    return _current_organization_id.get()


def require_current_organization_id() -> str:
    organization_id = _current_organization_id.get()
    if organization_id is None:
        raise TenantContextMissing("Контекст организации не установлен")
    return organization_id


@contextmanager
def organization_scope(organization_id: str) -> Iterator[None]:
    """Выполнить блок в контексте организации."""
    if organization_id is None:
        raise ValueError("organization_scope требует идентификатор организации")
    token = _current_organization_id.set(str(organization_id))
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
        raise RuntimeError(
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


class TenantQuerySet(models.QuerySet):
    def for_current_tenant(self) -> "TenantQuerySet":
        if _system_scope.get():
            return self
        organization_id = _current_organization_id.get()
        if organization_id is None:
            raise TenantContextMissing(
                f"Выборка {self.model.__name__} вне контекста организации. "
                f"Установите organization_scope() или system_scope()."
            )
        return self.filter(organization_id=organization_id)

    def _guard_write(self, organization_id) -> None:
        if _system_scope.get():
            return
        current = require_current_organization_id()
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
            if obj.organization_id is None and not _system_scope.get():
                obj.organization_id = require_current_organization_id()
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
        if in_system_scope():
            return super().save(*args, **kwargs)
        current = require_current_organization_id()
        if self.organization_id is None:
            self.organization_id = current
        elif str(self.organization_id) != current:
            raise TenantMismatch(
                "Запись в чужую организацию запрещена: "
                f"контекст {current}, объект {self.organization_id}"
            )
        return super().save(*args, **kwargs)
