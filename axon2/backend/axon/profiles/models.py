"""Черновик профиля, его версии и привязка адаптера (К-2, задача R3-30-01).

Три уровня строгости одной схемы (ТЗ роли R3, раздел 6.1), и это объясняет,
почему черновик и версия — разные таблицы, а не одна со статусом:

1. **черновик** хранит любой объект JSON до предела размера. Невалидный
   черновик допустим: мастер идёт по шагам, и требовать полноты на третьем из
   шести — значит не дать сохраниться;
2. **проверка по запросу** гоняет полный прогон по схеме и семантике;
3. **публикация** не пропускает ни одного нарушения.

Версия профиля неизменяема. Это не пожелание, а условие работы инварианта АИ-6:
диалог, начатый на версии N, доигрывается на версии N. Если бы `payload` можно
было поправить, переписывалась бы история уже состоявшихся разговоров — а
ссылаются на неё заявки, которые людям обещаны.

Неизменяемость держится **тремя независимыми преградами**: отказом в коде
модели, триггером базы и правами роли приложения. Каждая по отдельности
обходится — код мимо ORM, триггер правами владельца, права сменой роли, — а
вместе они закрывают все пути, которыми сюда можно попасть.
"""

from __future__ import annotations

import json
import uuid
from decimal import Decimal

from django.db import models

from axon.core.tenancy import TenantModel


class DecimalJSONDecoder(json.JSONDecoder):
    """Разбор JSON, в котором дробные числа становятся `Decimal`.

    Нужен контрольной сумме (К-2): двоичная плавающая точка не хранит `0.1`
    точно, и два прочтения одного документа могли бы дать разные байты, а
    значит разные суммы. Целые остаются целыми — у них этой беды нет.
    """

    def __init__(self, *args, **kwargs) -> None:
        kwargs["parse_float"] = Decimal
        super().__init__(*args, **kwargs)


class ProfileDraft(TenantModel):
    """Изменяемый черновик профиля. Один активный на организацию."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    payload = models.JSONField(default=dict, decoder=DecimalJSONDecoder)

    # Версия, от которой черновик начат. Пусто означает «с нуля».
    base_version = models.ForeignKey(
        "profiles.ProfileVersion",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )

    # Оптимистическая блокировка. Мастер настройки — длинная форма, и два
    # открытых окна редактируют один черновик. Без этого счётчика второе
    # сохранение молча затирает первое, и человек узнаёт об этом, не обнаружив
    # своей работы.
    revision = models.PositiveIntegerField(default=1)

    updated_by = models.ForeignKey(
        "organizations.User",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta(TenantModel.Meta):
        db_table = "profile_drafts"
        constraints = [*TenantModel.Meta.constraints]

    def __str__(self) -> str:
        return f"Черновик профиля {self.id} (правка {self.revision})"


class ProfileVersion(TenantModel):
    """Неизменяемый снимок профиля (К-2)."""

    class Status(models.TextChoices):
        PUBLISHED = "published", "Опубликована"
        ARCHIVED = "archived", "В архиве"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    # Сквозной номер в рамках организации, с единицы. Номер показывается людям
    # и пишется в примечание отката, поэтому он не идентификатор, а порядковый.
    number = models.PositiveIntegerField()

    schema_version = models.CharField(max_length=16)
    payload = models.JSONField(decoder=DecimalJSONDecoder)
    checksum = models.CharField(max_length=64)
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.PUBLISHED
    )

    created_by = models.ForeignKey(
        "organizations.User",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    published_at = models.DateTimeField(null=True, blank=True)
    note = models.TextField(blank=True, default="")

    class Meta(TenantModel.Meta):
        db_table = "profile_versions"
        ordering = ["-number"]
        constraints = [
            *TenantModel.Meta.constraints,
            # Вторая линия защиты от гонки при публикации. Первая — блокировка
            # строки счётчика организации; между чтением максимума и вставкой
            # всегда есть окно, у индекса окна нет.
            models.UniqueConstraint(
                fields=["organization", "number"],
                name="profile_versions_org_number_uq",
            ),
            models.CheckConstraint(
                condition=models.Q(number__gte=1),
                name="profile_versions_number_positive",
            ),
        ]
        indexes = [
            models.Index(
                fields=["organization", "status", "-number"],
                name="profile_versions_current_ix",
            )
        ]

    # — неизменяемость —
    #
    # Первая из трёх преград. Эта ловит обычный путь — код приложения; триггер
    # базы ловит прямой SQL, а права роли — попытку обойти триггер. Сообщение
    # называет причину, а не просто запрещает: тот, кто это увидит, должен
    # понять, что снимок менять нельзя в принципе, а не искать обходной путь.

    _НЕИЗМЕНЯЕМЫЕ = ("payload", "checksum", "number", "schema_version")

    def save(self, *args, **kwargs):
        if not self._state.adding:
            изменяемые = kwargs.get("update_fields")
            if изменяемые is None:
                raise NotImplementedError(
                    "Версия профиля — неизменяемый снимок (К-2 п. 1). "
                    "Изменение статуса делается через update_fields=['status', …]."
                )
            запрещённые = set(изменяемые) & set(self._НЕИЗМЕНЯЕМЫЕ)
            if запрещённые:
                raise NotImplementedError(
                    f"Поля {sorted(запрещённые)} версии профиля неизменяемы (К-2 п. 1). "
                    f"Новое содержание — это новая версия, а не правка старой."
                )
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise NotImplementedError(
            "Версия профиля не удаляется (К-2 п. 1): на неё ссылаются диалоги и "
            "заявки, начатые на ней (АИ-6)."
        )

    def __str__(self) -> str:
        return f"Версия профиля №{self.number} ({self.get_status_display()})"


class SandboxSnapshot(TenantModel):
    """Снимок черновика для проверки в тестовом чате (К-2 п. 6, ADR-0025).

    Зачем отдельная таблица, а не версия со статусом «пробная». Номер версии
    сквозной и обязательный, поэтому пробные снимки сдвигали бы нумерацию
    рабочих версий: история показывала бы «версия 1, версия 4, версия 9», и
    администратор не понимал бы, куда делись остальные.

    Зачем снимок, а не сам черновик. Разговор обязан доигрываться по той
    настройке, при которой начался (АИ-6). Правка черновика в соседней вкладке
    не должна менять смысл уже идущей проверки — иначе администратор смотрит
    на ответ, собранный наполовину по старым, наполовину по новым правилам.

    Поэтому снимок **неизменяем**, как и версия, и защищён так же: запрет в
    коде, триггер в базе, права роли.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)

    schema_version = models.CharField(max_length=16)
    payload = models.JSONField(decoder=DecimalJSONDecoder)
    checksum = models.CharField(max_length=64)

    # Черновик, с которого снят снимок. Нужен интерфейсу: по нему он понимает,
    # что проверяется именно текущая правка, а не вчерашняя. Ссылка не
    # защищающая: черновик меняется и может быть опубликован, снимок при этом
    # остаётся прежним.
    draft = models.ForeignKey(
        "profiles.ProfileDraft",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    draft_revision = models.PositiveIntegerField(default=0)

    created_by = models.ForeignKey(
        "organizations.User",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    # Срок годности. Снимок — копия черновика на момент «посмотреть», и хранить
    # их вечно незачем: администратор правит черновик десятки раз. Просроченный
    # снимок не даёт начать новый разговор; начатый доигрывается по нему же.
    expires_at = models.DateTimeField()

    class Meta(TenantModel.Meta):
        db_table = "sandbox_snapshots"
        ordering = ["-created_at"]
        constraints = [*TenantModel.Meta.constraints]
        indexes = [
            models.Index(
                fields=["organization", "-created_at"],
                name="sandbox_org_created_idx",
            ),
        ]

    # Неизменяемость: та же, что у версии профиля, и по той же причине.
    _НЕИЗМЕНЯЕМЫЕ = ("payload", "checksum", "schema_version")

    def save(self, *args, **kwargs):
        if not self._state.adding:
            изменяемые = kwargs.get("update_fields") or ()
            запрещённые = set(изменяемые) & set(self._НЕИЗМЕНЯЕМЫЕ)
            if not изменяемые or запрещённые:
                raise NotImplementedError(
                    "Снимок черновика неизменяем (ADR-0025): разговор песочницы "
                    "доигрывается по тому снимку, при котором начался. Новое "
                    "содержание — это новый снимок."
                )
        return super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"Снимок черновика {self.id} до {self.expires_at:%Y-%m-%d %H:%M}"


class AdapterBinding(TenantModel):
    """Привязка организации к предметному адаптеру и его настройкам (К-3).

    В базе лежит **ссылка** на секрет, а не его значение (АИ-2, К-1.3). Поэтому
    выписка из базы не даёт доступа к внешней системе, а экспорт профиля можно
    отдавать наружу, не вычищая его отдельно.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    adapter_name = models.CharField(max_length=64)
    adapter_version = models.CharField(max_length=16)
    config_ref = models.CharField(max_length=200, blank=True, default="")
    enabled = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta(TenantModel.Meta):
        db_table = "adapter_bindings"
        constraints = [
            *TenantModel.Meta.constraints,
            models.UniqueConstraint(
                fields=["organization", "adapter_name", "adapter_version"],
                name="adapter_bindings_org_name_version_uq",
            ),
        ]

    def __str__(self) -> str:
        return f"{self.adapter_name} {self.adapter_version}"
