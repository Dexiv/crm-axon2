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

import json

from django.db import transaction
from django.utils import timezone

from axon.core.ports.adapter_catalog import AdapterCatalog, default_catalog
from axon.core.profile.canonical import checksum
from axon.core.profile.export import build_export
from axon.core.profile.publishable import CODE_NOT_PUBLISHABLE, check_publishable
from axon.core.profile.secrets import (
    is_secret_name,
    scan_entropy,
    scan_pair,
    scan_secrets,
)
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


# ─────────────────────────── экспорт и импорт (К-1.3) ───────────────────────────


class ExportBlocked(RuntimeError):
    """Сканер нашёл в выгрузке то, что похоже на секрет.

    Fail-closed: выгрузка не отдаётся. Почистить найденное молча было бы хуже —
    человек получил бы файл, считал бы его полным, а в нём не хватало бы части
    настройки, и узнал бы об этом при импорте на чужом стенде.

    Сообщение называет путь и имя шаблона, но **не содержит найденного**: оно
    уходит в журнал и на экран, и положи мы туда значение — секрет утёк бы ровно
    тем путём, который здесь перекрывается.
    """


class ImportRejected(RuntimeError):
    """Документ не может стать черновиком этой организации (К-1.3).

    Четыре случая: чужая версия схемы, отсутствующий адаптер, ссылка на
    несуществующее поле, ссылка на несуществующую операцию. Все четыре — отказ
    на входе, до записи: импорт, создавший непубликуемый черновик, переложил бы
    разбор на человека, который файл не составлял.
    """

    def __init__(self, message: str, violations: list[Violation] | None = None) -> None:
        super().__init__(message)
        self.violations = violations or []


def build_export_document(
    payload: dict,
    *,
    exported_at=None,
    version_number: int | None = None,
) -> dict:
    """Собрать документ выгрузки: манифест и урезанный профиль.

    Чистая часть вынесена в `core.profile.export`, здесь — манифест и проверка
    сканером. Контрольная сумма считается **от выгруженного**, а не от исходной
    версии: профиль с удалёнными полями `pii` — другой документ, и сумма версии
    к нему уже не относится. Напиши мы в манифест сумму версии, импорт сверял бы
    файл с тем, чего в нём нет.
    """
    итог = build_export(payload)
    документ = {
        "_export": {
            "schema_version": SCHEMA_VERSION,
            # Номер версии, из которой сделана выгрузка. Нужен человеку: по
            # нему он отличает два файла друг от друга, а имя файла перестаёт
            # быть «profile (3).json». Импорт его не проверяет — номера сквозные
            # внутри организации, и в чужой организации номер ничего не значит.
            "version": version_number,
            "exported_at": (exported_at or timezone.now()).isoformat(
                timespec="seconds"
            ),
            "checksum": checksum(итог.profile),
            "warnings": [
                *(п.as_dict() for п in итог.warnings),
                *_подозрения_по_виду(итог.profile),
            ],
        },
        "profile": итог.profile,
    }
    _проверить_на_секреты(документ)
    return документ


def export_profile(*, number: int | None = None, exported_at=None) -> dict:
    """Выгрузить опубликованную версию профиля организации.

    По умолчанию — текущую. Выгружается именно версия, а не черновик: черновик
    может быть непубликуемым, и отправленный подрядчику файл с заведомо
    нерабочей настройкой — худший вид «почти готово».
    """
    require_current_organization_id()
    версия = (
        current_version()
        if number is None
        else ProfileVersion.objects.filter(number=number).first()
    )
    if версия is None:
        raise VersionNotFound(
            # Именно `is not None`: номер `0` — ложное значение, и прежняя
            # проверка отвечала на «версии 0 нет» фразой «версий нет вовсе».
            f"Версии №{number} нет в этой организации"
            if number is not None
            else "У организации нет опубликованной версии"
        )
    return build_export_document(
        версия.payload, exported_at=exported_at, version_number=версия.number
    )


def import_profile(
    документ: dict,
    *,
    catalog: AdapterCatalog | None = None,
    user=None,
    expected_revision: int | None = None,
) -> ProfileDraft:
    """Принять выгрузку и сделать из неё черновик (К-1.3).

    Именно черновик, а не версию: публикация идёт обычным путём, со всеми
    проверками и записью в историю. Импорт, создающий версию, был бы вторым
    путём публикации — и обходил бы то, что проверяет первый.
    """
    require_current_organization_id()

    if not isinstance(документ, dict):
        raise ImportRejected("Ожидался объект JSON с ключами `_export` и `profile`")

    манифест = документ.get("_export")
    профиль = документ.get("profile")
    if not isinstance(манифест, dict) or not isinstance(профиль, dict):
        raise ImportRejected(
            "В документе нет манифеста `_export` или профиля `profile`: "
            "импортируется файл выгрузки, а не произвольный JSON"
        )

    # Сумма сверяется до прочих проверок: испорченный файл незачем разбирать по
    # существу, а «файл повредился при пересылке» — самая частая причина, по
    # которой импорт не удаётся. Поле манифеста, которое никто не сверяет,
    # создаёт ложное чувство целости.
    сумма = манифест.get("checksum")
    if isinstance(сумма, str) and сумма and сумма != checksum(профиль):
        raise ImportRejected(
            "Контрольная сумма не совпадает с содержимым: файл повреждён или "
            "изменён после выгрузки"
        )

    # Сканер на входе, а не только на выходе. Выгрузка чужого стенда могла быть
    # сделана чем угодно, и секрет в принятом черновике — это секрет, который мы
    # приняли сами (АИ-2).
    if scan_secrets(json.dumps(профиль, ensure_ascii=False, default=str)):
        raise ImportRejected(
            "В документе есть похожее на секрет: уберите значение из файла и "
            "повторите. Значение не показано намеренно"
        )

    версия_схемы = манифест.get("schema_version")
    if версия_схемы != SCHEMA_VERSION:
        # Первая из четырёх проверок К-1.3. Документ чужой версии нельзя ни
        # принять, ни преобразовать: правила формы у версий разные, и «почти
        # подходит» здесь означает «сломается при публикации».
        raise ImportRejected(
            f"Несовпадение schema_version: в файле {версия_схемы!r}, "
            f"поддерживается {SCHEMA_VERSION!r}"
        )

    # Остальные три проверки — это ровно классы P3 (ссылки на поля), P4 (ссылки
    # на операции) и P5 (адаптер нужной версии). Они уже написаны для
    # публикации, и переписывать их здесь значило бы завести второе мнение о
    # том, что такое правильный профиль.
    # `catalog or default_catalog()` здесь был ошибкой: у реестра адаптеров
    # есть `__len__`, и пустой реестр, переданный явно, ложен — код молча брал
    # бы глобальный каталог вместо переданного (найдено ревью). Для теста,
    # передавшего пустой каталог нарочно, это означало бы чужой ответ.
    нарушения = check_publishable(
        профиль, catalog if catalog is not None else default_catalog()
    )
    if нарушения:
        первое = нарушения[0]
        raise ImportRejected(
            f"Документ не может стать профилем этой организации: "
            f"{первое.path} — {первое.message}",
            нарушения,
        )

    # Номер правки передаётся дальше как есть. Импорт **заменяет** черновик
    # организации, и у действующей организации черновик обычно есть: запись
    # вслепую затёрла бы чужую работу молча. Отказ при этом объясним — «укажите
    # номер правки, который вы видели», — и выполним: номер приходит с запросом.
    return save_draft(профиль, user=user, expected_revision=expected_revision)


def _подозрения_по_виду(профиль: dict) -> list[dict[str, str]]:
    """Длинные строки, похожие на ключ по виду (раздел 6.6: предупреждение).

    Не отказ, и это не послабление. Под эвристику попадают и законные вещи —
    длинный код, внешний идентификатор, — поэтому остановить ею выгрузку значило
    бы запретить законные профили. Но и промолчать нельзя: человек, которому
    выгрузка показала «вот эта строка похожа на ключ», проверит её сам.

    Проверяется только профиль: контрольная сумма в манифесте — ровно такая
    строка, и сообщать о ней значило бы предупреждать о собственной работе.
    """
    подозрения: list[dict[str, str]] = []
    for путь, значение in _строки(профиль, "profile"):
        if scan_entropy(значение):
            подозрения.append(
                {
                    "path": путь.removeprefix("profile."),
                    "reason": (
                        "строка похожа на ключ по виду; выгрузка не остановлена, "
                        "проверьте вручную (раздел 6.6)"
                    ),
                }
            )
    return подозрения


def _проверить_на_секреты(документ: dict) -> None:
    """Прогнать сканер по готовому документу (раздел 6.6 ТЗ роли R8).

    Проверяется готовый текст выгрузки, а не структура: секрет мог попасть в
    название, в описание, в примечание — куда угодно. Структурная проверка
    искала бы его только там, где мы догадались посмотреть.
    """
    # Проверяется каждое значение отдельно, а вместе с ним — пара «имя и
    # значение», собранная из последнего звена пути. Так путь находки точен
    # всегда.
    #
    # Прежде текст документа сканировался целиком и путь угадывался по
    # смещению: способ ошибался на значениях с переводом строки и кавычками
    # (их экранирует `json.dumps`), а при двух одинаковых значениях называл
    # путь первого. Затем место для таких находок помечалось «в документе
    # целиком» — честнее, но бесполезно: человеку нужно знать, что чинить
    # (найдено двумя заходами ревью).
    #
    # Пара собирается именно потому, что шаблон «имя — значение» охватывает их
    # обе: `"password": "qwerty"` виден только вместе, а по отдельности ни имя,
    # ни значение находкой не являются.
    места: set[str] = set()
    шаблоны: set[str] = set()
    профиль = документ.get("profile", {})
    for путь, значение in _строки(профиль, "profile"):
        имя = путь.rsplit(".", 1)[-1].split("[", 1)[0]
        for находка in (*scan_secrets(значение), *scan_pair(имя, значение)):
            места.add(путь.removeprefix("profile."))
            шаблоны.add(находка.pattern)

    # Разнесённая пара: имя секрета лежит в одном ключе, значение — в соседнем
    # (`{"kind": "password", "value": "qwerty"}`). В тексте они не рядом, и
    # шаблон «имя — значение» их не видит (найдено ревью).
    for путь, имя, значение in _разнесённые_пары(профиль, "profile"):
        for находка in scan_pair(имя, значение):
            места.add(путь.removeprefix("profile."))
            шаблоны.add(находка.pattern)

    if not шаблоны:
        return

    места = sorted(места)
    шаблоны = sorted(шаблоны)
    raise ExportBlocked(
        "Выгрузка остановлена: найдено похожее на секрет. "
        f"Шаблоны: {', '.join(шаблоны)}. Места: {', '.join(места)}. "
        "Значение не показано намеренно — уберите его из профиля и повторите."
    )


def _разнесённые_пары(узел, путь: str):
    """Пары «имя и значение», лежащие в соседних ключах одного объекта.

    Возвращает путь объекта, найденное имя и каждое из прочих его строковых
    значений. Объект, в котором имя секрета названо значением, подозрителен
    целиком: какое из соседних значений и есть секрет, заранее неизвестно.
    """
    if isinstance(узел, dict):
        строковые = {к: з for к, з in узел.items() if isinstance(з, str)}
        имена = [з for з in строковые.values() if is_secret_name(з)]
        if имена:
            for ключ, значение in строковые.items():
                if not is_secret_name(значение):
                    yield f"{путь}.{ключ}", имена[0], значение
        for ключ, значение in узел.items():
            yield from _разнесённые_пары(значение, f"{путь}.{ключ}")
    elif isinstance(узел, list):
        for место, значение in enumerate(узел):
            yield from _разнесённые_пары(значение, f"{путь}[{место}]")


def _строки(узел, путь: str):
    """Все строковые значения документа с их путями."""
    if isinstance(узел, dict):
        for ключ, значение in узел.items():
            yield from _строки(значение, f"{путь}.{ключ}")
    elif isinstance(узел, list):
        for место, значение in enumerate(узел):
            yield from _строки(значение, f"{путь}[{место}]")
    elif isinstance(узел, str):
        yield путь, узел
