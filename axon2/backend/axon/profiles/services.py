"""Черновик, публикация и откат профиля (задачи R3-60-01, 03, 04).

Здесь живут три действия, у каждого своя причина быть именно таким.

**Сохранение черновика** не требует полноты: мастер настройки идёт по шагам, и
отказ сохранить на третьем шаге из шести означал бы потерю введённого.
Защищается оптимистической блокировкой по номеру правки: мастер — длинная форма,
и два открытых окна редактируют один черновик. Без счётчика второе сохранение
молча затирает первое, и человек узнаёт об этом, не обнаружив своей работы.

**Публикация** проходит в одной транзакции, и порядок внутри неё важен:
блокировка строки организации → проверки P1–P5 → канонизация → контрольная сумма
→ вставка версии `number = max + 1` → перевод прежней версии в архив.

Блокировка нужна потому, что между чтением максимального номера и вставкой
всегда есть окно. Уникальный индекс `(organization, number)` — вторая линия:
даже если блокировку кто-то обойдёт, двух версий с одним номером не появится.

**Откат — это публикация** (К-2 п. 3), а не изменение истории. Версия K читается,
заново проходит все пять проверок и публикуется под новым номером. Повторная
проверка не формальность: адаптер мог исчезнуть, и версия K могла стать
непубликуемой — тогда нужен отказ с причиной, а не тихая порча.
"""

from __future__ import annotations

from django.db import transaction
from django.utils import timezone

from axon.core.ports.adapter_catalog import AdapterCatalog
from axon.core.profile.canonical import checksum
from axon.core.profile.publishable import CODE_NOT_PUBLISHABLE, check_publishable
from axon.core.profile.schema_builder import SCHEMA_VERSION
from axon.core.profile.validator import Violation
from axon.core.tenancy import require_current_organization_id
from axon.organizations.models import Organization
from axon.profiles.models import ProfileDraft, ProfileVersion


class DraftConflict(RuntimeError):
    """Черновик изменён кем-то другим с момента, когда его прочитали.

    Наружу это `409 E_CONFLICT`: не ошибка данных, а столкновение двух правок.
    Человеку надо показать чужие изменения, а не молча затереть их.
    """


class NotPublishable(RuntimeError):
    """Документ не прошёл проверки публикации (К-2 п. 5).

    Несёт все нарушения первого непройденного класса: указатель на первое
    попадает в поле ошибки К-10, остальные — в подробности.
    """

    def __init__(self, violations: list[Violation]) -> None:
        self.violations = violations
        первое = violations[0] if violations else None
        self.field = f"/{первое.path}" if первое and первое.path else None
        super().__init__(
            f"Профиль нельзя опубликовать: {первое}" if первое else "Профиль нельзя опубликовать"
        )

    @property
    def code(self) -> str:
        return CODE_NOT_PUBLISHABLE


class VersionNotFound(RuntimeError):
    """Версии с таким номером нет в этой организации."""


# ─────────────────────────── черновик ───────────────────────────


def save_draft(
    payload: dict,
    *,
    user=None,
    expected_revision: int | None = None,
) -> ProfileDraft:
    """Создать или обновить единственный черновик организации.

    `expected_revision` — номер правки, который был у черновика, когда его
    прочитали. Несовпадение означает, что за это время его изменили, и запись
    отклоняется. Пустое значение допускается только при создании: для правки
    существующего черновика вслепую нет законного случая.
    """
    with transaction.atomic():
        черновик = (
            ProfileDraft.objects.select_for_update().order_by("created_at").first()
        )

        if черновик is None:
            if expected_revision not in (None, 0):
                raise DraftConflict(
                    f"Черновика нет, а ожидалась правка {expected_revision}: "
                    f"видимо, его опубликовали или удалили"
                )
            return ProfileDraft.objects.create(payload=payload, updated_by=user)

        if expected_revision is None:
            raise DraftConflict(
                "Черновик уже существует: укажите номер правки, который вы видели. "
                "Запись вслепую затёрла бы чужие изменения."
            )
        if expected_revision != черновик.revision:
            raise DraftConflict(
                f"Черновик изменён: у вас правка {expected_revision}, "
                f"в базе {черновик.revision}"
            )

        черновик.payload = payload
        черновик.revision += 1
        черновик.updated_by = user
        черновик.save(update_fields=["payload", "revision", "updated_by", "updated_at"])
        return черновик


def current_draft() -> ProfileDraft | None:
    return ProfileDraft.objects.order_by("created_at").first()


# ─────────────────────────── публикация ───────────────────────────


def current_version() -> ProfileVersion | None:
    """Версия, которую получают новые диалоги (К-2 п. 4)."""
    return ProfileVersion.objects.filter(
        status=ProfileVersion.Status.PUBLISHED
    ).order_by("-number").first()


def publish(
    payload: dict,
    *,
    catalog: AdapterCatalog,
    user=None,
    note: str = "",
) -> ProfileVersion:
    """Опубликовать документ новой версией.

    Проверки идут до любой записи: отказ не должен оставлять следов.
    """
    организация = require_current_organization_id()

    нарушения = check_publishable(payload, catalog)
    if нарушения:
        raise NotPublishable(нарушения)

    сумма = checksum(payload)

    with transaction.atomic():
        # Блокировка строки организации: она же счётчик версий. Между чтением
        # максимума и вставкой всегда есть окно, и без блокировки два
        # одновременных обращения выдадут один номер.
        #
        # Именно `get`, а не `exists`: последний превращается в `SELECT EXISTS`,
        # и блокировка строки при этом теряется — запрос вернулся бы, ничего не
        # заблокировав, и защита выглядела бы работающей.
        Organization.objects.select_for_update().get(pk=организация)

        предыдущая = current_version()
        следующий = (
            ProfileVersion.objects.order_by("-number")
            .values_list("number", flat=True)
            .first()
            or 0
        ) + 1

        версия = ProfileVersion.objects.create(
            number=следующий,
            schema_version=SCHEMA_VERSION,
            payload=payload,
            checksum=сумма,
            status=ProfileVersion.Status.PUBLISHED,
            created_by=user,
            published_at=timezone.now(),
            note=note,
        )

        if предыдущая is not None:
            предыдущая.status = ProfileVersion.Status.ARCHIVED
            предыдущая.save(update_fields=["status"])

        return версия


def rollback_to(number: int, *, catalog: AdapterCatalog, user=None) -> ProfileVersion:
    """Откатиться к версии с указанным номером (К-2 п. 3).

    История не переписывается: создаётся новая версия с содержанием старой.
    Равенство контрольных сумм новой и старой версии — штатный признак того,
    что откат прошёл правильно.
    """
    источник = ProfileVersion.objects.filter(number=number).first()
    if источник is None:
        raise VersionNotFound(f"Версии №{number} нет в этой организации")

    return publish(
        источник.payload,
        catalog=catalog,
        user=user,
        note=f"откат к версии {number}",
    )
