"""Снимок профиля, каким его видит адаптер (К-1, К-3, ADR-0024).

Контракт К-3 передаёт адаптеру `profile_version_id`, но не способ его
разыменовать. Идентификатор без способа прочитать то, на что он указывает, —
бесполезное поле, поэтому способ приходится определить, и он здесь.

ЧТО АДАПТЕР ВИДИТ В ПРОФИЛЕ И ЧЕГО НЕ ВИДИТ. Видит ассортимент, валюту, шкалу
денег, пояс и запасной прайс-лист — то есть настройку организации, которой он
параметризован. Не видит ни полей заявки, ни сценария, ни переписки: читается
не документ целиком, а выжимка нужных разделов, и состав выжимки — этот модуль.

Почему чтение снимка — не нарушение «адаптер не обращается к моделям CRM».
`ProfileVersion` не модель CRM: это неизменяемый снимок настройки, по которому
адаптер работает, а заявки, диалоги, сообщения и карточки клиентов ему
по-прежнему недоступны (запрет проверяется контрактом зависимостей). Решение и
его цена записаны в ADR-0024.

Снимок читается **один раз на вызов** и дальше не меняется. Иначе две половины
одного расчёта могли бы опираться на разные версии профиля, а это прямое
нарушение АИ-6: ход, начатый на версии N, доигрывается на версии N.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable

from axon.adapters.common import errors
from axon.core.ports.domain_adapter import AdapterError, Money


@dataclass(frozen=True)
class Service:
    """Услуга профиля: то, что организация вообще предлагает (К-1, `services[]`)."""

    code: str
    title: str
    unit: str
    attrs: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ProfileSnapshot:
    """Выжимка версии профиля, нужная адаптеру."""

    version_id: str
    number: int
    currency: str
    money_scale: int
    timezone: str
    locale: str
    pricing_mode: str
    #: Как организация называется для клиента. Нужно системной инструкции
    #: ассистента: обращение от безымянной организации выглядит подделкой.
    company_name: str = ""
    #: Пожелание к стилю ответов из профиля (К-1, `assistant.style_hint`).
    style_hint: str = ""
    #: Имя и версия предметного адаптера: по ним он берётся из реестра (К-3).
    adapter_name: str = ""
    adapter_version: str = ""
    #: Группы правил проверки ответа, включённые профилем (К-6).
    verification_groups: tuple[str, ...] = ()
    #: Сколько раз ассистенту разрешено переписать ответ. Верхняя граница — 2
    #: (К-6): третья попытка означает, что модель не справляется, и спорить с
    #: ней дальше дешевле не станет.
    max_corrections: int = 2
    #: Поля заявки, сценарий и перечень операций. Адаптеру они не нужны, но
    #: снимок читает и ассистент: два разных читателя одного документа однажды
    #: разошлись бы в том, что считать его содержанием.
    fields: tuple[dict[str, Any], ...] = ()
    scenario: dict[str, Any] = field(default_factory=dict)
    operations: tuple[str, ...] = ()
    services: tuple[Service, ...] = ()
    fallback_prices: dict[str, Money] = field(default_factory=dict)

    def service(self, code: str) -> Service | None:
        for услуга in self.services:
            if услуга.code == code:
                return услуга
        return None

    def titles(self) -> dict[str, str]:
        """Пары «код услуги, заголовок» для фактов хода (G2)."""
        return {у.code: у.title for у in self.services}

    def fallback(self, code: str) -> Money | None:
        """Запасная цена услуги, если профиль её задаёт.

        Запасная цена — это цена, назначенная человеком в профиле, а не
        придуманная адаптером. Поэтому её отсутствие даёт отказ
        `RATE_NOT_FOUND`, а не ноль.
        """
        if self.pricing_mode != "list":
            return None
        return self.fallback_prices.get(code)

    def fallback_ref(self) -> str:
        """Ссылка на источник запасной цены: сам профиль, с номером версии."""
        return f"profile:fallback@v{self.number}"


#: Чем адаптер разыменовывает `ctx.profile_version_id`.
ProfileReader = Callable[[str], ProfileSnapshot]


ШКАЛА_ПО_УМОЛЧАНИЮ = 2

#: Сколько исправлений ответа разрешено, если профиль не говорит иного (К-6).
ПОПРАВОК_ПО_УМОЛЧАНИЮ = 2


def _шкала(значение) -> int:
    """Число знаков после запятой у валюты профиля.

    Негодное значение заменяется обычной двузначной шкалой, а не обрушивает
    чтение: снимок читается и на пути сборки фактов хода, где отказывать
    некому. Документ со сломанной шкалой до публикации не доходит — его
    останавливает класс P1.
    """
    if isinstance(значение, bool) or not isinstance(значение, int):
        return ШКАЛА_ПО_УМОЛЧАНИЮ
    return значение


def snapshot_of(version) -> ProfileSnapshot:
    """Собрать выжимку из строки версии профиля."""
    payload = version.payload or {}
    meta = payload.get("meta") or {}
    цены = payload.get("pricing") or {}
    шкала = _шкала(meta.get("money_scale"))

    запасные: dict[str, Money] = {}
    for строка in цены.get("fallback_price_list") or []:
        if not isinstance(строка, dict):
            continue
        код = строка.get("service_code")
        сумма = строка.get("amount_minor")
        валюта = строка.get("currency")
        if (
            isinstance(код, str)
            and isinstance(сумма, int)
            and not isinstance(сумма, bool)
            and сумма >= 0
            and isinstance(валюта, str)
        ):
            запасные[код] = Money(amount_minor=сумма, currency=валюта, scale=шкала)

    # Заголовок и единица читаются с запасным значением, а не по ключу: снимок
    # собирается в том числе на пути сборки фактов хода, который права на отказ
    # не имеет. Документ без заголовка услуги — это дефект профиля, но факты
    # хода не то место, где о нём узнают.
    услуги = tuple(
        Service(
            code=у["code"],
            title=str(у.get("title") or у["code"]),
            unit=str(у.get("unit") or ""),
            attrs=dict(у.get("attrs") or {}),
        )
        for у in payload.get("services") or []
        if isinstance(у, dict) and isinstance(у.get("code"), str)
    )

    компания = payload.get("company") or {}
    ассистент = payload.get("assistant") or {}
    адаптер = payload.get("adapter") or {}
    проверка = payload.get("verification") or {}
    поправок = проверка.get("max_corrections")

    return ProfileSnapshot(
        version_id=str(version.id),
        number=version.number,
        company_name=str(компания.get("legal_name") or meta.get("name") or ""),
        style_hint=str(ассистент.get("style_hint") or ""),
        adapter_name=str(адаптер.get("name") or ""),
        adapter_version=str(адаптер.get("version") or ""),
        verification_groups=tuple(
            г for г in (проверка.get("enabled_groups") or ()) if isinstance(г, str)
        ),
        max_corrections=(
            поправок
            if isinstance(поправок, int) and not isinstance(поправок, bool)
            else ПОПРАВОК_ПО_УМОЛЧАНИЮ
        ),
        fields=tuple(
            п for п in payload.get("fields") or [] if isinstance(п, dict)
        ),
        scenario=dict(payload.get("scenario") or {}),
        operations=tuple(
            о for о in payload.get("operations") or [] if isinstance(о, str)
        ),
        currency=str(meta.get("currency", "")),
        money_scale=шкала,
        timezone=str(meta.get("timezone", "UTC")),
        locale=str(meta.get("locale", "")),
        pricing_mode=str(цены.get("mode", "adapter")),
        services=услуги,
        fallback_prices=запасные,
    )


def read_profile(version_id: str) -> ProfileSnapshot:
    """Прочитать снимок версии профиля текущей организации.

    Выборка идёт менеджером с подстановкой тенанта, поэтому версия профиля
    чужой организации неотличима от несуществующей (АИ-10): адаптер, которому
    подсунули чужой идентификатор, получит отказ, а не чужие настройки.
    """
    from axon.profiles.models import ProfileVersion

    версия = ProfileVersion.objects.filter(pk=version_id).first()
    if версия is None:
        raise AdapterError(
            errors.PROFILE_UNAVAILABLE,
            f"Версия профиля {version_id} недоступна в этой организации: "
            f"работать по ней нельзя (АИ-6)",
        )
    return snapshot_of(версия)
