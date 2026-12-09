"""Изоляция тенантов.

Реализует инвариант АИ-10 и порядок проверок из К-10 (ADR-0021).

Главная мысль: принадлежность организации обеспечивается не дисциплиной разработчика,
а способом получения данных. Объект запрашивается уже с фильтром по организации из
контекста, поэтому чужой объект просто не находится, и `404` возвращается сам собой —
раньше, чем дело дойдёт до проверки прав роли.

Правило, которое это защищает (К-10, таблица порядка проверок):
    1. аутентификация          -> 401
    2. тенант и существование  -> 404      <- здесь, и только здесь
    3. права роли              -> 403
    4. состояние объекта       -> 409
Шаги 2 и 3 нельзя менять местами: иначе на чужой объект вернётся 403 и раскроет его
существование.
"""

from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator

from django.db import models

# Организация текущего запроса или текущей задачи очереди.
# Заполняется посредником для HTTP и явной установкой в воркере.
# Никогда не заполняется из тела запроса или строки запроса (АИ-10).
_current_organization_id: ContextVar[str | None] = ContextVar(
    "current_organization_id", default=None
)

# Признак работы вне тенанта: миграции, обслуживающие задачи, генератор тестовых данных.
_system_scope: ContextVar[bool] = ContextVar("system_scope", default=False)


class TenantContextMissing(RuntimeError):
    """Выборка тенантных данных вне контекста организации.

    Это ошибка программиста, а не пользователя: значит, обработчик или задача не
    установили контекст. Падаем громко на этапе разработки, а не отдаём чужие данные.
    """


def get_current_organization_id() -> str | None:
    return _current_organization_id.get()


@contextmanager
def organization_scope(organization_id: str) -> Iterator[None]:
    """Выполнить блок в контексте организации."""
    token = _current_organization_id.set(str(organization_id))
    try:
        yield
    finally:
        _current_organization_id.reset(token)


@contextmanager
def system_scope() -> Iterator[None]:
    """Единственный разрешённый обход фильтра по тенанту.

    Применяется только там, где работа идёт поверх всех организаций: миграции,
    резервное копирование, генератор тестовых данных, сторожевая задача очереди
    (ADR-0001). Каждое использование должно быть видно при чтении кода — поэтому
    это явный менеджер контекста, а не флаг в настройках.
    """
    token = _system_scope.set(True)
    try:
        yield
    finally:
        _system_scope.reset(token)


class TenantQuerySet(models.QuerySet):
    """Набор записей, уже ограниченный организацией из контекста."""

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


class TenantManager(models.Manager.from_queryset(TenantQuerySet)):
    """Менеджер по умолчанию для тенантных моделей.

    `get_queryset` уже отфильтрован. Это и есть реализация АИ-10: получить чужой
    объект через обычную выборку невозможно, потому что фильтр стоит до любого
    условия, которое напишет разработчик.
    """

    def get_queryset(self) -> TenantQuerySet:
        return super().get_queryset().for_current_tenant()


class AllObjectsManager(models.Manager.from_queryset(TenantQuerySet)):
    """Менеджер без фильтра.

    Нужен миграциям и обслуживающим задачам. Обращение к нему в коде обработчиков
    запрещено и ловится линтером инварианта АИ-10 (ADR-0005, матрица зависимостей).
    """


class TenantModel(models.Model):
    """Базовая модель тенантной сущности.

    Наследование даёт три вещи сразу: поле организации, менеджер с принудительным
    фильтром по умолчанию и уникальный индекс по паре «организация, идентификатор».
    Последний нужен для составных внешних ключей: связанная запись не сможет
    сослаться на объект чужой организации даже на уровне базы.
    """

    organization = models.ForeignKey(
        "organizations.Organization",
        on_delete=models.PROTECT,
        related_name="+",
        db_index=True,
    )

    objects = TenantManager()
    all_objects = AllObjectsManager()

    class Meta:
        abstract = True
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "id"],
                name="%(app_label)s_%(class)s_org_id_uq",
            )
        ]
