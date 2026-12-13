"""Интерфейс предметного адаптера (К-3).

Единственная точка связи ядра с предметной областью. Ядро знает только этот
интерфейс и ни одной реализации — это и есть инвариант АИ-1, из которого
следует главное обещание работы: новый вид бизнеса подключается настройкой, а
не правкой кода.

Три требования к реализациям, каждое с причиной:

* **адаптер не обращается к моделям CRM.** Всё, что ему нужно о текущем
  разговоре, приходит в `AdapterContext`; остальное он берёт из своего
  источника. Иначе «общие интерфейсы» превратились бы в общий доступ к базе,
  и заменить адаптер стало бы нельзя;
* **адаптер не выбрасывает исключений наружу.** Любой сбой превращается в
  `OperationResult` со статусом `failed` или `unknown`. Необработанное
  исключение из адаптера обрушило бы ход ассистента, а клиент получил бы
  молчание вместо ответа;
* **`facts_for_reply` обязателен.** Это перенос научного ядра прежней системы:
  ответ модели проверяется ТОЛЬКО против фактов текущего хода (К-6). Нет факта
  — проверка отвечает «не могу подтвердить» (АИ-7), а не пропускает ответ.

Отдельно о статусе `unknown`: он не синоним отказа. «Операция не выполнена» и
«неизвестно, выполнена ли» — разные вещи, и второе требует сначала спросить
статус, а не повторять операцию (ТЗ 3.2.3). Слияние этих двух случаев приводит к
повторному выполнению уже выполненной операции.

Модуль на стандартной библиотеке: `core.ports` — это интерфейсы (ADR-0022).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from decimal import Decimal
from enum import StrEnum


class Capability(StrEnum):
    """Что адаптер умеет. Профиль не может требовать большего (К-2 п. 5, P4)."""

    SEARCH_OFFERS = "search_offers"
    QUOTE = "quote"
    # Имя задано контрактом К-3 дословно. Переименовать значило бы разойтись с
    # замороженным контрактом ради замороженного же инварианта — расхождение
    # между ними записано в журнал, пункт Р-30, и решать его должен R1.
    CREATE_BOOKING = "create_booking"  # инвариант АИ-1: разрешено, имя из контракта К-3
    OPERATION_STATUS = "operation_status"
    SCHEDULE = "schedule"


class OperationStatusCode(StrEnum):
    OK = "ok"
    FAILED = "failed"
    # Результат неизвестен: сначала запросить статус, не повторять (ТЗ 3.2.3).
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Money:
    """Сумма целым числом в минимальных единицах (АИ-8).

    Дробных денег здесь нет и быть не может: двоичная плавающая точка не хранит
    `0.1` точно, и на длинном счёте ошибка накапливается в реальные деньги.
    """

    amount_minor: int
    currency: str
    scale: int = 2

    def __post_init__(self) -> None:
        if isinstance(self.amount_minor, float):
            raise TypeError(
                "Сумма задана числом с плавающей точкой: деньги хранятся целым "
                "в минимальных единицах (АИ-8)"
            )


@dataclass(frozen=True)
class AdapterContext:
    """Всё, что адаптер знает о текущем разговоре.

    Список намеренно короткий: что не передано — того адаптер и не узнает.
    Организация здесь для того, чтобы адаптер обращался к своему источнику от
    имени нужной компании, а не чтобы ходить в базу CRM.
    """

    organization_id: str
    profile_version_id: str
    locale: str
    timezone: str
    currency: str
    request_id: str
    idempotency_key: str | None = None


@dataclass(frozen=True)
class Offer:
    offer_id: str
    title: str
    attrs: dict[str, object] = field(default_factory=dict)
    # Ложь означает «источник не даёт сведений о наличии». Это не то же самое,
    # что «нет в наличии», и ассистенту нельзя путать одно с другим (АИ-13).
    availability_known: bool = True


@dataclass(frozen=True)
class QuoteLine:
    code: str
    title: str
    qty: Decimal
    unit_price: Money
    total: Money


@dataclass(frozen=True)
class Quote:
    offer_id: str
    total: Money
    # Разбивка — источник для проверки суммы правилом G1 (К-6). Без неё
    # проверка может сравнить только итог, а ошибку в одной строке не заметит.
    lines: list[QuoteLine]
    valid_until: str | None = None
    # АИ-13: расчёт цены НЕ подтверждает наличие. Сказать «забронировано» можно
    # только после успешной операции.
    availability_confirmed: bool = False
    source_ref: str | None = None


@dataclass(frozen=True)
class OperationResult:
    status: OperationStatusCode
    operation_ref: str | None
    idempotency_key: str
    payload: dict[str, object] = field(default_factory=dict)
    error_code: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.status is OperationStatusCode.OK


@dataclass(frozen=True)
class FactSet:
    """Факты текущего хода. Только против них проверяется текст ответа (К-6).

    Пустая коллекция и отсутствие значения значат разное. Пустой список сумм —
    «сумм в этом ходе не было». `None` в наличии — «источник не знает».
    Проверка обязана различать: в первом случае упоминание суммы в ответе
    неподтверждаемо, во втором — неизвестно, и это разные вердикты (АИ-7).
    """

    sums: list[Money] = field(default_factory=list)
    currencies: list[str] = field(default_factory=list)
    services: list[str] = field(default_factory=list)
    conditions: list[str] = field(default_factory=list)
    statuses: dict[str, str] = field(default_factory=dict)
    availability: dict[str, bool | None] = field(default_factory=dict)
    source_refs: list[str] = field(default_factory=list)


class BaseDomainAdapter(ABC):
    """Предметный адаптер.

    Какие реализации существуют, ядро не знает и знать не должно (АИ-1):
    их перечень — дело реестра, который живёт вне ядра.
    """

    name: str
    version: str

    @abstractmethod
    def capabilities(self) -> set[Capability]:
        """Какие операции адаптер поддерживает на деле."""

    @abstractmethod
    def search_offers(self, query: dict, ctx: AdapterContext) -> list[Offer]:
        """Подобрать варианты. Пустой список — законный ответ."""

    @abstractmethod
    def quote(self, offer_id: str, params: dict, ctx: AdapterContext) -> Quote:
        """Рассчитать стоимость варианта. Наличие при этом не подтверждается."""

    @abstractmethod
    def create_booking(self, params: dict, ctx: AdapterContext) -> OperationResult:
        """Выполнить предметную операцию. Повтор с тем же ключом не создаёт второй."""

    @abstractmethod
    def operation_status(self, operation_ref: str, ctx: AdapterContext) -> OperationResult:
        """Узнать судьбу операции. Нужен после `unknown`."""

    @abstractmethod
    def facts_for_reply(self, turn_context: dict) -> FactSet:
        """Факты хода для проверки ответа (К-6)."""


class AdapterError(RuntimeError):
    """Сбой внутри адаптера, выраженный кодом (ADR-0024).

    Код обязателен, а не желателен. Контракт К-3 описывает исход **операции**
    (`OperationResult` с `error_code`), но ничего не говорит про отказ чтения:
    `search_offers` и `quote` операциями не являются и «результат операции»
    вернуть не могут. Без кода вызывающему осталось бы разбирать текст
    сообщения, а текст — это объяснение человеку, и он меняется.

    Наружу, в ядро, это исключение не выходит там, где контракт обещал
    `OperationResult`: исполнитель операции превращает его в отказ с тем же
    кодом. Для чтений исключение и есть ответ.
    """

    def __init__(self, code: str, message: str = "") -> None:
        self.code = code
        super().__init__(message or code)
