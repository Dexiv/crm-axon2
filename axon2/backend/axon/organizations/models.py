"""Организации и пользователи.

Это конфигурация, а не поток операций, поэтому хранится обычными таблицами,
а не событиями (раздел 2 контрактов, способ хранения).

Организация — тенант. Всё остальное в системе принадлежит организации, и
принадлежность проверяется раньше прав роли (К-10, ADR-0021).
"""

from __future__ import annotations

import uuid

from django.contrib.auth.models import AbstractBaseUser, BaseUserManager, PermissionsMixin
from django.db import models
from django.db.models.functions import Lower


class Organization(models.Model):
    """Тенант. Корень изоляции данных."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    name = models.CharField(max_length=255)
    slug = models.SlugField(max_length=100, unique=True)

    # Публичный ключ виджета веб-чата (К-12, ADR-0013). Не секрет: он только
    # указывает, к какой организации относится чат. Секретом является токен
    # сессии, который выдаётся в ответ.
    widget_key = models.CharField(max_length=64, unique=True, db_index=True)

    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "organizations"
        ordering = ["name"]

    def __str__(self) -> str:
        return self.name

    def delete(self, *args, **kwargs):
        """Удаление организации идёт поверх тенантов — иначе оно молчаливо.

        Django собирает связанные объекты через `_base_manager`, то есть мимо
        фильтра приложения. Мимо политики построчной защиты базы он при этом не
        идёт: вне контекста организации сборщик не увидел бы ни строк проекций, ни
        записей журнала, решил бы, что ссылаться на организацию нечему, и удалил бы
        её. Защита `PROTECT` не сработала бы, а база сообщила бы о нарушении
        ссылочной целостности только на фиксации транзакции — далеко от причины.

        Поэтому вне контекста сборщику даётся обзор поверх всех организаций.

        Внутри контекста своей организации обзор не нужен: сборщик видит её
        собственные строки, что для удаления своей организации и правильно.

        Внутри контекста чужой организации удаление отвергается. Выдать сборщику
        обзор поверх тенантов было бы ровно тем повышением доступа, которое
        запрещает `system_scope()`, а оставить как есть — хуже: сборщик не увидел бы
        чужих строк, `PROTECT` не сработал бы, а политика базы скрыла бы саму
        удаляемую строку, и удаление «успешно» затронуло бы ноль строк. Молчаливый
        успех там, где ничего не произошло, — это дефект, который ищут днями.
        """
        from axon.core.tenancy import (
            TenantMismatch,
            get_current_organization_id,
            system_scope,
        )

        current = get_current_organization_id()
        if current is None:
            with system_scope():
                return super().delete(*args, **kwargs)
        if str(self.pk) != current:
            raise TenantMismatch(
                "Удаление чужой организации запрещено: "
                f"контекст {current}, организация {self.pk}"
            )
        return super().delete(*args, **kwargs)


class UserManager(BaseUserManager):
    def create_user(self, email: str, password: str | None = None, **extra):
        if not email:
            raise ValueError("Электронная почта обязательна")
        user = self.model(email=self.normalize_email(email), **extra)
        user.set_password(password)
        user.save(using=self._db)
        return user

    def create_superuser(self, email: str, password: str, **extra):
        extra.setdefault("is_staff_portal", True)
        extra.setdefault("is_superuser", True)
        extra.setdefault("role", User.Role.ADMIN)
        return self.create_user(email, password, **extra)


class User(AbstractBaseUser, PermissionsMixin):
    """Пользователь системы.

    Роли заданы контрактом (раздел 2): администратор управляет своей компанией,
    сотрудник ведёт доступные ему заявки и диалоги, клиент работает через веб-чат.

    Роль `client` существует для случая, когда у клиента есть учётная запись.
    Обычный путь другой: клиент веб-чата не регистрируется, ему выдаётся
    анонимная сессия (К-12), а его данные живут в карточке клиента.
    """

    class Role(models.TextChoices):
        ADMIN = "admin", "Администратор"
        STAFF = "staff", "Сотрудник"
        CLIENT = "client", "Клиент"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    # Пользователь всегда принадлежит одной организации. Поле не вынесено в
    # TenantModel намеренно: модель пользователя нужна аутентификации до того,
    # как контекст организации установлен, поэтому фильтрующий менеджер здесь
    # неприменим. Изоляция пользователей проверяется явно в сервисах.
    organization = models.ForeignKey(
        Organization, on_delete=models.PROTECT, related_name="users"
    )

    # Почта уникальна глобально, а не в пределах организации. Так требует Django
    # от поля входа, и это здесь правильный размен: иначе вход потребовал бы
    # выбирать организацию до аутентификации — лишний экран и лишняя поверхность
    # атаки ради редкого случая. Человек, работающий в двух компаниях, заводит
    # две учётные записи; на изоляцию данных это никак не влияет.
    email = models.EmailField(unique=True)
    full_name = models.CharField(max_length=255, blank=True)
    role = models.CharField(max_length=16, choices=Role.choices, default=Role.STAFF)

    is_active = models.BooleanField(default=True)
    # Доступ в рабочее место. Назван не `is_staff`, чтобы не путать с ролью
    # сотрудника: административная панель Django и роль в предметной области —
    # разные вещи.
    is_staff_portal = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    objects = UserManager()

    USERNAME_FIELD = "email"
    REQUIRED_FIELDS = []

    class Meta:
        db_table = "users"
        constraints = [
            # Регистр почты не должен создавать вторую учётную запись.
            models.UniqueConstraint(Lower("email"), name="users_email_lower_uq"),
            # Цель для составных внешних ключей из тенантных таблиц.
            models.UniqueConstraint(
                fields=["organization", "id"], name="users_org_id_uq"
            ),
        ]
        indexes = [models.Index(fields=["organization", "role"])]

    def __str__(self) -> str:
        return f"{self.email} ({self.get_role_display()})"

    @property
    def is_staff(self) -> bool:
        """Совместимость с административной панелью Django."""
        return self.is_staff_portal
