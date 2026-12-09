"""Карточка клиента, её контакты и сессия клиента веб-чата (К-12, ADR-0013).

Хранятся обычными таблицами, а не событиями: по ADR-0005 событийная модель нужна
там, где требуются история, воспроизведение и защита от гонок, — это диалог,
заявка и ход ассистента. Карточка клиента — справочные данные; её история ценности
не несёт, а хранение событиями усложнило бы поиск по контакту без выигрыша.

`ClientSession` — то, чем держится анонимный веб-чат: клиент не регистрируется, он
открывает чат и пишет. Сессия связывает публичный ключ виджета с организацией, а
токен в защищённом cookie — с конкретным диалогом.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid

from django.db import models
from django.utils import timezone

from axon.core.tenancy import TenantModel

# Срок жизни сессии клиента (К-12). Продлевается при каждом обращении.
SESSION_LIFETIME = timezone.timedelta(days=30)

# Имя cookie с токеном сессии чата. Объявлено здесь, рядом с самой сессией:
# это её часть, а не деталь слоя представления. Читают его и посредник, и
# обработчики чата — одно имя в двух местах разошлось бы молча.
COOKIE_NAME = "axon_client"

# Длина токена в байтах. 32 байта — 256 бит случайности: перебор невозможен,
# а в cookie это 64 шестнадцатеричных знака.
TOKEN_BYTES = 32


def normalize_contact(kind: str, value: str) -> str:
    """Привести контакт к виду, по которому ищется дубль.

    Нормализация нужна, потому что один и тот же человек напишет телефон
    пятью способами, и без неё в организации появятся пять карточек одного
    клиента. Правила заданы ТЗ роли R2, раздел 6.1:

    * телефон — только `+` и цифры;
    * почта — нижний регистр;
    * остальное — обрезка пробелов и нижний регистр.
    """
    value = (value or "").strip()
    if kind == ClientContact.Kind.PHONE:
        digits = "".join(знак for знак in value if знак.isdigit())
        return f"+{digits}" if digits else ""
    return value.lower()


class Client(TenantModel):
    """Карточка клиента организации."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    full_name = models.CharField(max_length=200)
    note = models.TextField(max_length=4000, blank=True, default="")

    # Архив вместо удаления: на карточку ссылаются диалоги и заявки, а удаление
    # оставило бы их без клиента. Признак архива не влияет на изоляцию.
    archived_at = models.DateTimeField(null=True, blank=True)

    # Пустое значение означает «создан ассистентом»: карточка возникает из
    # разговора, когда никакого сотрудника за ней нет.
    created_by = models.ForeignKey(
        "organizations.User",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta(TenantModel.Meta):
        db_table = "clients"
        ordering = ["full_name"]
        constraints = [
            *TenantModel.Meta.constraints,
            models.CheckConstraint(
                condition=models.Q(full_name__gt=""),
                name="clients_full_name_not_empty",
            ),
        ]

    def __str__(self) -> str:
        return self.full_name


class ClientContact(TenantModel):
    """Контакт клиента. Часть карточки, отдельной сущностью не считается."""

    class Kind(models.TextChoices):
        PHONE = "phone", "Телефон"
        EMAIL = "email", "Почта"
        TELEGRAM = "telegram", "Telegram"
        WHATSAPP = "whatsapp", "WhatsApp"
        OTHER = "other", "Другое"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # Единственное место, где каскад допустим: контакт без клиента не существует.
    # Самих клиентов при этом не удаляют — их архивируют.
    client = models.ForeignKey(Client, on_delete=models.CASCADE, related_name="contacts")
    kind = models.CharField(max_length=16, choices=Kind.choices)
    value = models.CharField(max_length=200)
    value_normalized = models.CharField(max_length=200)

    class Meta(TenantModel.Meta):
        db_table = "client_contacts"
        constraints = [
            *TenantModel.Meta.constraints,
            # Дубль контакта внутри организации отклоняет индекс, а не проверка в
            # коде: между проверкой и записью всегда есть окно, у индекса его нет.
            models.UniqueConstraint(
                fields=["organization", "kind", "value_normalized"],
                name="client_contacts_org_kind_value_uq",
            ),
        ]

    def save(self, *args, **kwargs):
        self.value_normalized = normalize_contact(self.kind, self.value)
        return super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.get_kind_display()}: {self.value}"


def new_token() -> str:
    return secrets.token_hex(TOKEN_BYTES)


def token_hash(token: str) -> str:
    """Отпечаток токена. В базе хранится он, а не сам токен (К-12).

    Выписка из базы не даёт войти ни в одну сессию: отпечаток обратно в токен не
    превращается. Соль здесь не нужна — токен сам по себе содержит 256 бит
    случайности, перебор по словарю к нему неприменим.
    """
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class ClientSession(TenantModel):
    """Анонимная сессия клиента веб-чата (К-12, ADR-0013).

    Ровно один диалог на сессию. Потеря cookie означает новый диалог: объединение
    с прежним возможно только действием сотрудника. Автоматическое связывание по
    телефону или почте запрещено контрактом — оно позволило бы постороннему
    выдать себя за клиента, назвав его номер.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    client = models.ForeignKey(Client, on_delete=models.PROTECT, related_name="sessions")

    # Идентификатор агрегата диалога, а не внешний ключ: у диалога нет таблицы,
    # он восстанавливается из журнала событий (ADR-0005). К-12 называет это
    # полем `fk` — расхождение записано в журнал, пункт Р-26.
    dialog_id = models.UUIDField()

    token_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta(TenantModel.Meta):
        db_table = "client_sessions"
        constraints = [*TenantModel.Meta.constraints]
        indexes = [
            models.Index(
                fields=["organization", "dialog_id"], name="client_sessions_org_dlg_ix"
            )
        ]

    @property
    def is_usable(self) -> bool:
        return self.revoked_at is None and self.expires_at > timezone.now()

    def touch(self) -> None:
        """Продлить сессию при обращении (К-12 п. 1).

        Пишутся только два поля: сессия обновляется на каждом сообщении, и
        переписывать всю строку ради метки времени незачем.
        """
        now = timezone.now()
        self.last_seen_at = now
        self.expires_at = now + SESSION_LIFETIME
        self.save(update_fields=["last_seen_at", "expires_at"])
