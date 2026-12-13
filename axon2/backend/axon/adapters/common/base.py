"""Общая часть предметного адаптера (К-3, ADR-0024).

Здесь лежит всё, что у `hotel` и `sport` обязано совпадать, и ничего из того,
что им положено различать. Граница проведена по одному признаку: **обещания
контракта К-3 держит этот модуль, предметные правила — наследник.**

Что обеспечивает база, одинаково для любой реализации:

* итог расчёта равен сумме строк, валюта равна валюте профиля, шкала равна
  `meta.money_scale`, `availability_confirmed` всегда `False` (АИ-13). Наследник
  отдаёт только разбивку — собрать `Quote` он не может, а значит и нарушить эти
  четыре обещания тоже;
* **повтор по ключу идемпотентности разбирается до любой проверки параметров.**
  Это не оптимизация. Операция уже выполнена, и перепроверять условия, при
  которых её когда-то приняли, бессмысленно: тариф мог смениться, дата заезда —
  наступить, услуга — исчезнуть из профиля. Проверь их — и повтор ответит
  отказом на то, что в источнике лежит выполненным, а вызывающий решит, что
  операции нет, и создаст вторую;
* ссылка на операцию выводится из ключа **хешем**, а не отрезанием первых
  знаков: ключи вида `evt:2026-12-13:…` или упорядоченные по времени UUID
  совпадают началом, и две разные операции получили бы одну ссылку;
* ни одно исключение не выходит наружу там, где контракт обещал
  `OperationResult`, — кроме нарушения изоляции тенанта. Оно не сбой источника,
  а ошибка кода, и превратить его в обычный отказ значит скрыть;
* «источник не ответил», «ответ потерян» и «база не ответила на фиксации» дают
  разные статусы: `FAILED`, `UNKNOWN`, `UNKNOWN`. Слияние первого с остальными —
  это двойные брони, поэтому перевод живёт в одном месте;
* `facts_for_reply` собирается общим кодом. Расхождение двух адаптеров в том,
  что считать подтверждённым, означало бы, что в одном профиле проверка ответа
  строже, чем в другом.

Что остаётся наследнику: правила своей области, состав вариантов, разбивка цены,
выполнение операции, чтение её записи и вывод ссылки на вариант из записи.

Экземпляр создаётся на запрос и состояния между вызовами не хранит: всё нужное о
разговоре приходит в `AdapterContext`. Источник и чтение профиля принимаются
параметрами конструктора — не ради гибкости, а ради контрактного набора тестов,
которому нужно подменить источник сбойным (C13, C14).
"""

from __future__ import annotations

import hashlib
import logging
from abc import abstractmethod
from copy import deepcopy
from dataclasses import dataclass, field
from typing import Any

from django.db import InterfaceError, OperationalError

from axon.adapters.common import errors
from axon.adapters.common.facts import build_fact_set
from axon.adapters.common.money import MoneyMismatch, sum_lines
from axon.adapters.common.profile import ProfileReader, ProfileSnapshot, read_profile
from axon.adapters.common.source import (
    AdapterSource,
    NoAvailability,
    ResponseLost,
    SourceUnavailable,
    scope_of,
)
from axon.core.ports.domain_adapter import (
    AdapterContext,
    AdapterError,
    BaseDomainAdapter,
    Capability,
    FactSet,
    Money,
    Offer,
    OperationResult,
    OperationStatusCode,
    Quote,
    QuoteLine,
)
from axon.core.tenancy import (
    TenantContextMissing,
    TenantIsolationViolation,
    organization_scope,
)

logger = logging.getLogger(__name__)

#: Сколько знаков хеша ключа попадает в ссылку на операцию. 32 знака
#: шестнадцатеричной записи — это 128 бит: совпадение ссылок у разных ключей
#: невозможно на практике, а ссылка остаётся читаемой в журнале и в поддержке.
REF_HASH_CHARS = 32

#: Предел длины ключа идемпотентности. Колонка в таблицах адаптеров того же
#: размера: более длинный ключ не сохранить, и узнать об этом надо до операции,
#: а не из ошибки базы после неё.
MAX_KEY_CHARS = 128

#: Вид запроса, которым спрашивают расписание (возможность `SCHEDULE`).
KIND_SCHEDULE = "schedule"


@dataclass(frozen=True)
class PriceBreakdown:
    """Разбивка цены, как её посчитал предметный адаптер.

    Итога здесь нет нарочно: его считает база сложением строк. Позволь наследнику
    вернуть свой итог — и однажды он разойдётся со строками, а правило G1 начнёт
    выносить приговор верному ответу.
    """

    lines: list[QuoteLine]
    valid_until: str | None = None
    source_ref: str | None = None


@dataclass(frozen=True)
class Reservation:
    """Исход предметной операции у источника.

    Ссылки на вариант здесь нет: её выводит из записи сам адаптер методом
    `_offer_id_of`. Так новая операция и повтор по ключу дают **одну и ту же**
    ссылку — ту, что соответствует записи в источнике, а не параметрам
    последнего запроса. Иначе повтор с другими параметрами подтвердил бы наличие
    варианта, который никто не бронировал.
    """

    #: `confirmed` либо `pending_staff` (см. `errors.BOOKING_STATES`).
    state: str
    #: Запись операции: она же попадает в `payload` результата.
    payload: dict[str, Any] = field(default_factory=dict)


class DomainAdapterBase(BaseDomainAdapter):
    """Предметный адаптер: общая часть."""

    #: Имя и версия — по ним адаптер находится в реестре (К-3).
    name: str = ""
    version: str = ""

    #: Возможности реализации. Профиль не может требовать большего (класс P4).
    CAPABILITIES: frozenset[Capability] = frozenset()

    #: Приставка ссылки на операцию. Делает ссылки разных адаптеров различимыми
    #: в журнале и в поддержке, не требуя заглядывать в таблицу.
    REF_PREFIX: str = ""

    def __init__(
        self,
        source: AdapterSource | None = None,
        profile_reader: ProfileReader | None = None,
    ) -> None:
        self.source = source if source is not None else self.default_source()
        self._профиль = profile_reader or read_profile

    @classmethod
    @abstractmethod
    def default_source(cls) -> AdapterSource:
        """Источник по умолчанию: собственные таблицы адаптера."""

    def capabilities(self) -> set[Capability]:
        return set(self.CAPABILITIES)

    # ─────────────────────────── чтения ───────────────────────────

    def search_offers(self, query: dict, ctx: AdapterContext) -> list[Offer]:
        self._require(Capability.SEARCH_OFFERS)
        запрос = deepcopy(query or {})
        if запрос.get("kind") == KIND_SCHEDULE:
            self._require(Capability.SCHEDULE)
        профиль = self._снимок(ctx)
        with _как_отказ_чтения():
            варианты = self._offers(запрос, ctx, профиль)
        # Пустой список — законный ответ (C04). `None` законным ответом не
        # является: он разошёлся бы по коду и всплыл далеко от причины.
        return list(варианты or [])

    def quote(self, offer_id: str, params: dict, ctx: AdapterContext) -> Quote:
        self._require(Capability.QUOTE)
        параметры = deepcopy(params or {})
        профиль = self._снимок(ctx)
        with _как_отказ_чтения():
            разбивка = self._breakdown(offer_id, параметры, ctx, профиль)
        итог = self._итог(разбивка, профиль)
        if итог.currency != ctx.currency:
            # Валюта профиля разошлась с валютой разговора. Пересчитать нельзя:
            # курс назначает организация, а не адаптер.
            raise AdapterError(
                errors.CURRENCY_MISMATCH,
                f"Профиль считает в {итог.currency}, а разговор ведётся "
                f"в {ctx.currency}: конвертации у адаптера нет",
            )
        return Quote(
            offer_id=offer_id,
            total=итог,
            lines=list(разбивка.lines),
            valid_until=разбивка.valid_until,
            # АИ-13: расчёт цены наличия не подтверждает. Значение задаётся здесь,
            # а не наследником, именно поэтому.
            availability_confirmed=False,
            source_ref=разбивка.source_ref,
        )

    # ─────────────────────────── операции ───────────────────────────

    def create_booking(self, params: dict, ctx: AdapterContext) -> OperationResult:
        ключ = ctx.idempotency_key
        if Capability.CREATE_BOOKING not in self.CAPABILITIES:
            return self._отказ(errors.NOT_SUPPORTED, ключ)
        if not isinstance(ключ, str) or not ключ.strip():
            # Без ключа повтор события создал бы вторую бронь. Операция не
            # выполняется вовсе — ни одной записи (АИ-5).
            return self._отказ(errors.IDEMPOTENCY_KEY_REQUIRED, None)
        if len(ключ) > MAX_KEY_CHARS:
            # Ключ, который негде сохранить, не защищает от повтора. Отказать
            # сразу честнее, чем выполнить операцию и упасть на записи ключа.
            return self._отказ(errors.INVALID_PARAMS, None)

        ссылка = self.operation_ref_for(ключ)
        try:
            # Повтор разбирается ПЕРВЫМ: до проверки параметров, до чтения
            # профиля и до расчёта. Смотри пояснение в начале модуля.
            прежняя = self._operation_by_key(ключ, ctx)
            if прежняя is not None:
                return self._успех(прежняя, ключ, ссылка)

            профиль = self._снимок(ctx)
            запись = self._reserve(deepcopy(params or {}), ctx, профиль, ссылка)
        except AdapterError as отказ:
            return self._отказ(отказ.code, ключ)
        except NoAvailability as отказ:
            # Источник знает, что мест нет. Перевод здесь, а не в каждом
            # адаптере: код проверяется контрактным набором у любой реализации.
            return self._отказ(errors.NO_AVAILABILITY, ключ, причина=str(отказ))
        except SourceUnavailable:
            # Источник не ответил: операция НЕ выполнена, повтор допустим.
            return self._отказ(errors.SOURCE_UNAVAILABLE, ключ)
        except ResponseLost:
            # Запрос ушёл, ответ потерян. Выполнена операция или нет —
            # неизвестно. Повторять нельзя: сначала `operation_status`
            # (ТЗ 3.2.3). Ссылка известна заранее, потому и выведена из ключа.
            return self._неизвестно(ссылка, ключ)
        except (TenantContextMissing, TenantIsolationViolation):
            # Нарушение изоляции тенанта — не сбой источника, а ошибка кода.
            # Контракт К-3 запрещает выпускать наружу исключения сбоя; это
            # исключение другого рода, и превратить его в «источник недоступен»
            # значит скрыть нарушение под видом временной неполадки.
            raise
        except (OperationalError, InterfaceError):
            # База не ответила. Если это случилось на фиксации, операция могла
            # пройти: исход неизвестен, и повторять его нельзя.
            logger.exception(
                "Адаптер %s %s: база не ответила при операции %s",
                self.name, self.version, ссылка,
            )
            return self._неизвестно(ссылка, ключ)
        except Exception:  # noqa: BLE001 — контракт К-3: наружу исключений нет
            # Необработанное исключение из адаптера обрушило бы ход ассистента, и
            # клиент получил бы молчание. В журнал оно уходит целиком, наружу —
            # кодом: подробности сбоя клиенту не показываются (К-10).
            logger.exception(
                "Адаптер %s %s: сбой при выполнении операции %s",
                self.name, self.version, ссылка,
            )
            return self._отказ(errors.INTERNAL_ERROR, ключ)

        return self._успех(
            {**запись.payload, "booking_state": запись.state}, ключ, ссылка
        )

    def operation_status(
        self, operation_ref: str, ctx: AdapterContext
    ) -> OperationResult:
        if Capability.OPERATION_STATUS not in self.CAPABILITIES:
            return self._отказ(errors.NOT_SUPPORTED, ctx.idempotency_key)
        try:
            запись = self._operation(operation_ref, ctx)
        except (SourceUnavailable, ResponseLost):
            # Неизвестно не значит «не выполнено»: источник просто не ответил на
            # вопрос. Отвечать `FAILED` здесь значит разрешить повтор операции,
            # которая могла быть выполнена.
            return self._неизвестно(operation_ref, ctx.idempotency_key)
        except (TenantContextMissing, TenantIsolationViolation):
            raise
        except (OperationalError, InterfaceError):
            logger.exception(
                "Адаптер %s %s: база не ответила при чтении операции %s",
                self.name, self.version, operation_ref,
            )
            return self._неизвестно(operation_ref, ctx.idempotency_key)
        except Exception:  # noqa: BLE001 — контракт К-3: наружу исключений нет
            logger.exception(
                "Адаптер %s %s: сбой при чтении операции %s",
                self.name, self.version, operation_ref,
            )
            return self._отказ(errors.INTERNAL_ERROR, ctx.idempotency_key)

        if запись is None:
            return self._отказ(
                errors.OPERATION_NOT_FOUND, ctx.idempotency_key, ref=operation_ref
            )
        return self._успех(запись, ctx.idempotency_key or "", operation_ref)

    # ─────────────────────────── факты хода ───────────────────────────

    def facts_for_reply(self, turn_context: dict) -> FactSet:
        """Факты текущего хода (К-6).

        Метод НЕ ходит в источник и ничего не пишет: он описывает то, что
        инструменты уже вычислили в этом ходе. Утверждение, которого в ходе не
        было, фактического основания не получает — иначе проверка подтверждала
        бы то, чего никто не считал.

        Единственное обращение к базе — чтение снимка профиля, и только если ход
        называет версию. Организацию метод берёт из `turn_context`, если она там
        названа; иначе работает в уже установленном контексте вызывающего. Без
        контекста вовсе чтение упадёт громко: ассортимент из ниоткуда — это
        факты из ниоткуда.
        """
        ход = turn_context or {}
        варианты = list(ход.get("offers") or [])
        расчёты = list(ход.get("quotes") or [])
        операции = list(ход.get("operations") or [])

        услуги: dict[str, str] = {}
        условия: list[str] = []
        версия = ход.get("profile_version_id")
        if версия:
            профиль = self._снимок_версии(str(версия), ход.get("organization_id"))
            услуги = профиль.titles()
            условия = self._conditions(ход, профиль)

        return build_fact_set(
            offers=варианты,
            quotes=расчёты,
            operations=операции,
            services=услуги,
            staff_confirmations=ход.get("staff_confirmations") or (),
            conditions=условия,
            sold_out=self._sold_out(варианты),
        )

    def _conditions(self, turn_context: dict, профиль: ProfileSnapshot) -> list[str]:
        """Условия, которые источник сообщил явно.

        База знает одно такое условие — срок действия расчёта: его возвращает сам
        контракт К-3 полем `valid_until`. Остальное предметно, и добавляет его
        наследник. Выдумывать условия нельзя: подтверждённым считается только то,
        что сказал источник.
        """
        условия = []
        for расчёт in turn_context.get("quotes") or []:
            if расчёт.valid_until:
                условия.append(f"Расчёт действителен до {расчёт.valid_until}")
        return условия

    def _sold_out(self, offers: list[Offer]) -> set[str]:
        """Варианты, про которые источник явно сказал «мест нет».

        По умолчанию таких нет: «источник не сообщил» — это `None` в наличии, и
        именно так обязан выглядеть ответ адаптера, который о занятости не знает.
        """
        return set()

    # ─────────────────────────── служебное ───────────────────────────

    def operation_ref_for(self, idempotency_key: str) -> str:
        """Ссылка на операцию, выведенная из ключа идемпотентности.

        Детерминированность здесь — условие работы с потерянным ответом: статус
        операции можно спросить, даже не получив её ссылку от источника
        (ТЗ 3.2.3).

        Хеш, а не первые знаки ключа. Ключи бывают осмысленные
        (`evt:2026-12-13:…`) и упорядоченные по времени (UUID версии 7) — такие
        совпадают началом, и две разные операции получили бы одну ссылку: вторая
        не записалась бы вовсе, а вопрос о статусе вернул бы чужую запись.
        """
        отпечаток = hashlib.sha256(idempotency_key.encode("utf-8")).hexdigest()
        return f"{self.REF_PREFIX}:{отпечаток[:REF_HASH_CHARS]}"

    def _require(self, возможность: Capability) -> None:
        if возможность not in self.CAPABILITIES:
            raise AdapterError(
                errors.NOT_SUPPORTED,
                f"Адаптер {self.name} {self.version} не заявляет возможность "
                f"{возможность}: профиль, который её требует, не публикуется (P4)",
            )

    def _итог(self, разбивка: PriceBreakdown, профиль: ProfileSnapshot) -> Money:
        """Итог расчёта: сумма итогов строк, без отдельного округления.

        Единственное место, где складываются деньги. Поэтому расхождение валют
        внутри разбивки здесь же превращается в код `CURRENCY_MISMATCH`, а не
        уходит наружу голой ошибкой значения.
        """
        try:
            return sum_lines(
                разбивка.lines, currency=профиль.currency, scale=профиль.money_scale
            )
        except MoneyMismatch as сбой:
            raise AdapterError(errors.CURRENCY_MISMATCH, str(сбой)) from сбой

    def _снимок(self, ctx: AdapterContext) -> ProfileSnapshot:
        """Снимок профиля в контексте организации из `AdapterContext` (АИ-10).

        Вход в контекст обязателен: без него выборка версии профиля либо упадёт
        (контекста нет), либо, в системной области, не будет сужена до
        организации вовсе — и адаптер получил бы настройку чужой компании.
        """
        with scope_of(ctx):
            return self._профиль(str(ctx.profile_version_id))

    def _снимок_версии(self, версия: str, организация: Any) -> ProfileSnapshot:
        """Снимок профиля для фактов хода: организация приходит ходом, если есть."""
        if организация:
            with organization_scope(str(организация)):
                return self._профиль(версия)
        return self._профиль(версия)

    def _успех(
        self, запись: dict, ключ: str, ссылка: str | None = None
    ) -> OperationResult:
        """Успешный исход из записи источника.

        Один и тот же путь для новой операции, для повтора по ключу и для ответа
        о статусе: ссылка на вариант выводится из записи, а не из параметров
        последнего запроса. Иначе повтор с другими параметрами подтвердил бы
        наличие того, чего никто не бронировал.
        """
        payload = dict(запись)
        вариант = self._offer_id_of(запись)
        if вариант:
            payload["offer_id"] = вариант
        return OperationResult(
            status=OperationStatusCode.OK,
            operation_ref=запись.get("operation_ref") or ссылка,
            idempotency_key=запись.get("idempotency_key") or ключ,
            payload=payload,
        )

    def _неизвестно(self, ссылка: str | None, ключ: str | None) -> OperationResult:
        return OperationResult(
            status=OperationStatusCode.UNKNOWN,
            operation_ref=ссылка,
            idempotency_key=ключ or "",
        )

    def _отказ(
        self,
        код: str,
        ключ: str | None,
        *,
        ref: str | None = None,
        причина: str = "",
    ) -> OperationResult:
        if причина:
            logger.info(
                "Адаптер %s %s: операция отклонена (%s): %s",
                self.name, self.version, код, причина,
            )
        return OperationResult(
            status=OperationStatusCode.FAILED,
            operation_ref=ref,
            idempotency_key=ключ or "",
            error_code=код,
        )

    # ─────────────────── что реализует предметный адаптер ───────────────────

    @abstractmethod
    def _offers(
        self, query: dict, ctx: AdapterContext, профиль: ProfileSnapshot
    ) -> list[Offer]:
        """Подобрать варианты по запросу. Проверка параметров — здесь же."""

    @abstractmethod
    def _breakdown(
        self, offer_id: str, params: dict, ctx: AdapterContext, профиль: ProfileSnapshot
    ) -> PriceBreakdown:
        """Разложить цену варианта на строки. Итог посчитает база."""

    @abstractmethod
    def _reserve(
        self,
        params: dict,
        ctx: AdapterContext,
        профиль: ProfileSnapshot,
        operation_ref: str,
    ) -> Reservation:
        """Выполнить предметную операцию. Повтор по ключу сюда не доходит."""

    @abstractmethod
    def _operation(self, operation_ref: str, ctx: AdapterContext) -> dict | None:
        """Прочитать запись операции по её ссылке. `None`, если такой нет."""

    @abstractmethod
    def _operation_by_key(self, key: str, ctx: AdapterContext) -> dict | None:
        """Прочитать запись операции по ключу идемпотентности.

        Нужна разбору повтора, который идёт до любой проверки параметров.
        """

    @abstractmethod
    def _offer_id_of(self, запись: dict) -> str | None:
        """Вывести ссылку на вариант из записи операции.

        Без неё факты хода не смогут сказать, наличие **чего** подтверждено, и
        ассистент не вправе будет сказать «забронировано» даже после успешной
        операции — в том числе когда успех пришёл ответом о статусе.
        """


class _как_отказ_чтения:
    """Перевод сбоев источника в отказ чтения с кодом (К-3, ADR-0024).

    Чтение не меняет мир, поэтому «результат операции» ему вернуть не на чем:
    операции не было. Потерянный ответ на чтении равнозначен отсутствию ответа —
    спрашивать нечего, повторить можно.

    Нарушение изоляции тенанта сквозь этот перевод проходит нетронутым: оно не
    сбой источника, и притворяться недоступностью ему незачем.
    """

    def __enter__(self) -> None:
        return None

    def __exit__(self, тип, значение, след) -> bool:
        if тип is not None and issubclass(тип, (SourceUnavailable, ResponseLost)):
            raise AdapterError(
                errors.SOURCE_UNAVAILABLE, "Источник адаптера не ответил"
            ) from значение
        if тип is not None and issubclass(тип, NoAvailability):
            raise AdapterError(errors.NO_AVAILABILITY, str(значение)) from значение
        return False
