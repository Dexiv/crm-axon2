"""Исполнение инструментов в пределах одного хода (К-7, К-8, задача R4-60-08).

Здесь предложение модели превращается в действие — или не превращается. Что
проверяется до исполнения, описано в `validator.py`; здесь — как исполняется и
что возвращается модели.

Три решения, каждое с ценой ошибки:

* **ключи идемпотентности выводятся из хода, а не случайны** (К-8). Повтор
  доставки задачи означает повтор тех же вызовов: случайный ключ дал бы вторую
  бронь на то же место. Ключ считается от организации, диалога, хода, имени
  операции и аргументов — повтор того же вызова в том же ходе получает тот же
  ключ, а другой вызов — другой;
* **заявка получает идентификатор, выведенный из хода.** Создать её дважды
  нельзя не потому, что мы проверяем, а потому что второй раз получится тот же
  идентификатор, и агрегат откажет сам;
* **число вызовов на ход ограничено.** Модель, зациклившаяся на поиске,
  потратила бы весь бюджет хода до единого ответа клиенту.

Что уходит модели: короткий ответ без внутренних подробностей сверх того, что
ей нужно для следующего шага. Суммы отдаются и числом, и готовой строкой:
складывать и форматировать деньги модель не должна — для этого есть расчёт, а
её арифметика ничем не проверяется.
"""

from __future__ import annotations

import hashlib
import logging
import uuid
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any, Mapping

from axon.adapters.common.profile import ProfileSnapshot
from axon.adapters.registry import AdapterUnavailable, registry as adapters
from axon.assistant.models import AssistantTurn
from axon.assistant.tools import specs
from axon.assistant.tools.validator import ToolRejection, validate_call
from axon.core.dialog.aggregate import Dialog
from axon.core.events.aggregate import AggregateNotFound, DomainError
from axon.core.events.models import ConcurrencyError
from axon.core.ports.domain_adapter import (
    AdapterContext,
    AdapterError,
    Offer,
    OperationResult,
    OperationStatusCode,
    Quote,
)
from axon.core.ports.llm_provider import ToolCall
from axon.core.profile.scenario import TurnState, current_stage, stage_operations
from axon.core.request.aggregate import Request

logger = logging.getLogger(__name__)

#: Сколько вызовов инструментов допускается в одном ходе. Предел не про
#: экономию: модель, зациклившаяся на подборе, потратила бы весь срок хода и
#: клиент не получил бы ответа вовсе.
MAX_CALLS = 8

CODE_LIMIT = "too_many_calls"
CODE_ADAPTER = "adapter_error"
CODE_INTERNAL = "internal_error"

#: Пространство имён для идентификаторов заявок, выведенных из ключа (К-8).
#: Постоянное: иначе повтор хода после перезапуска дал бы другую заявку.
ПРОСТРАНСТВО_ЗАЯВОК = uuid.UUID("8f1c4c2e-3a0b-4a1e-9f4a-7c2b5d6e8a90")


@dataclass
class ToolOutcome:
    """Исход одного вызова: что уходит модели и что записать в журнал."""

    call_id: str
    name: str
    payload: dict[str, Any]
    rejection: ToolRejection | None = None

    @property
    def rejected(self) -> bool:
        return self.rejection is not None


@dataclass
class ToolSession:
    """Инструменты одного хода: исполнение и накопленные факты.

    Накопление здесь не удобство, а требование К-6: ответ проверяется против
    фактов **того же хода**. Поэтому всё, что инструменты вычислили, остаётся в
    этом объекте и уходит в сборку фактов, а не теряется между вызовами.
    """

    turn: AssistantTurn
    profile: ProfileSnapshot
    today: date
    locale: str = "ru-RU"

    #: Песочница: разговор идёт по снимку черновика, а не по версии (ADR-0025).
    #:
    #: Поиск и расчёт работают по настоящему каталогу — чтение безопасно, а
    #: проверять настройку на выдуманных ценах бессмысленно: администратор
    #: смотрит именно на свои. Изменяющие операции до адаптера не доходят.
    sandbox: bool = False

    offers: list[Offer] = field(default_factory=list)
    quotes: list[Quote] = field(default_factory=list)
    operations: list[OperationResult] = field(default_factory=list)
    sold_out: set[str] = field(default_factory=set)
    field_values: dict[str, Any] = field(default_factory=dict)
    succeeded: set[str] = field(default_factory=set)
    request_id: uuid.UUID | None = None
    handoff_reason: str | None = None
    calls: int = 0

    #: Журнал вызовов хода: `[{name, ok, error}]` в порядке обращения.
    #:
    #: Пишется и для отвергнутых вызовов — именно они и интересны при разборе:
    #: «ассистент пытался оформить, но ему не дали» и «ассистент не пытался» —
    #: разные события, и по ответу клиенту они неразличимы.
    journal: list[dict[str, Any]] = field(default_factory=list)

    # ─────────────────────────── состояние разговора ───────────────────────────

    @property
    def state(self) -> TurnState:
        return TurnState(
            field_values=dict(self.field_values),
            succeeded_operations=frozenset(self.succeeded),
        )

    @property
    def stage(self) -> str | None:
        """Этап считается заново после каждого вызова: записанное клиентом
        значение может открыть следующий этап прямо внутри хода."""
        return current_stage(self.profile.scenario, self.state)

    def tools(self) -> list:
        return specs.build_tools(
            fields=self.profile.fields,
            allowed=self._разрешённые(),
        )

    def turn_context(self) -> dict[str, Any]:
        """Факты хода для проверки ответа (К-6)."""
        return {
            "profile_version_id": str(self.turn.profile_version_id),
            "organization_id": str(self.turn.organization_id),
            "offers": list(self.offers),
            "quotes": list(self.quotes),
            "operations": list(self.operations),
            "sold_out": sorted(self.sold_out),
        }

    # ─────────────────────────── исполнение ───────────────────────────

    def run(self, вызов: ToolCall) -> ToolOutcome:
        """Проверить и исполнить вызов. Исключений наружу не выпускает."""
        if self.calls >= MAX_CALLS:
            return self._отказ(
                вызов,
                ToolRejection(
                    CODE_LIMIT,
                    f"В одном обращении допускается не более {MAX_CALLS} вызовов",
                ),
            )
        self.calls += 1

        отказ = validate_call(
            вызов,
            fields=self.profile.fields,
            profile_operations=self._операции_профиля(),
            stage_operations=self._разрешённые(),
            today=self.today,
        )
        if отказ is not None:
            return self._отказ(вызов, отказ)

        аргументы = вызов.arguments if isinstance(вызов.arguments, dict) else {}
        try:
            payload = self._исполнить(вызов.name, аргументы)
        except AdapterError as сбой:
            # Отказ адаптера — обычный исход, а не поломка: источник мог не
            # ответить, тарифа могло не быть. Модель должна узнать причину.
            return self._отказ(
                вызов, ToolRejection(CODE_ADAPTER, _пояснение(сбой.code))
            )
        except (DomainError, AggregateNotFound, ConcurrencyError) as сбой:
            return self._отказ(вызов, ToolRejection(CODE_ADAPTER, str(сбой)))
        except Exception:  # noqa: BLE001 — вызов инструмента не валит ход
            logger.exception(
                "Ход %s: сбой инструмента %s", self.turn.id, вызов.name
            )
            return self._отказ(
                вызов,
                ToolRejection(CODE_INTERNAL, "Инструмент сейчас недоступен"),
            )
        return ToolOutcome(call_id=вызов.id, name=вызов.name, payload=payload)

    def _исполнить(self, имя: str, аргументы: Mapping[str, Any]) -> dict[str, Any]:
        if имя == "search_offers":
            return self._поиск(аргументы)
        if имя == "quote":
            return self._расчёт(аргументы)
        if имя == "create_booking":
            return self._операция(аргументы)
        if имя == "operation_status":
            return self._статус(аргументы)
        if имя == "create_request":
            return self._создать_заявку(аргументы)
        if имя == "update_request":
            return self._изменить_заявку(аргументы)
        if имя == "handoff":
            return self._передать(аргументы)
        raise AssertionError(f"инструмент {имя} прошёл проверку, но не исполняется")

    # ─────────────────────────── предметные ───────────────────────────

    def _поиск(self, аргументы: Mapping[str, Any]) -> dict[str, Any]:
        варианты = self._адаптер().search_offers(dict(аргументы), self._ctx())
        self.offers.extend(варианты)
        self.sold_out |= {
            в.offer_id
            for в in варианты
            if в.availability_known and в.attrs.get("free_units") == 0
        }
        return {
            "offers": [
                {
                    "offer_id": в.offer_id,
                    "title": в.title,
                    "availability_known": в.availability_known,
                    **{к: з for к, з in в.attrs.items() if не_служебное(к)},
                }
                for в in варианты[:10]
            ],
            "count": len(варианты),
        }

    def _расчёт(self, аргументы: Mapping[str, Any]) -> dict[str, Any]:
        ссылка = str(аргументы.get("offer_id"))
        расчёт = self._адаптер().quote(
            ссылка, _без_служебных(аргументы), self._ctx()
        )
        self.quotes.append(расчёт)
        return {
            "offer_id": расчёт.offer_id,
            "total_minor": расчёт.total.amount_minor,
            "currency": расчёт.total.currency,
            # Готовая строка нужна не для красоты: складывать и форматировать
            # деньги модель не должна, её арифметика ничем не проверяется.
            "total_text": _деньгами(расчёт.total.amount_minor, расчёт.total.scale,
                                    расчёт.total.currency),
            "lines": [
                {
                    "title": с.title,
                    "qty": str(с.qty),
                    "total_text": _деньгами(
                        с.total.amount_minor, с.total.scale, с.total.currency
                    ),
                }
                for с in расчёт.lines
            ],
            "valid_until": расчёт.valid_until,
            # АИ-13: расчёт наличия не подтверждает, и модель узнаёт об этом
            # прямо из ответа инструмента, а не из общих наставлений.
            "availability_confirmed": False,
        }

    def _операция(self, аргументы: Mapping[str, Any]) -> dict[str, Any]:
        ключ = self._ключ("create_booking", аргументы)
        if self.sandbox:
            return self._запомнить_операцию(
                "create_booking", _понарошку(ключ, аргументы)
            )
        исход = self._адаптер().create_booking(
            _без_служебных(аргументы) | {"offer_id": аргументы.get("offer_id")},
            self._ctx(ключ),
        )
        return self._запомнить_операцию("create_booking", исход)

    def _статус(self, аргументы: Mapping[str, Any]) -> dict[str, Any]:
        ссылка = str(аргументы.get("operation_ref"))
        if self.sandbox and ссылка.startswith(ПРИЗНАК_ПЕСОЧНИЦЫ):
            # Статус пробной операции спрашивается у песочницы, а не у
            # источника: в источнике её нет, и он ответил бы «не найдено» —
            # то есть ассистент сообщил бы клиенту о сбое там, где всё удалось.
            return self._запомнить_операцию(
                "operation_status", _понарошку(ссылка.split(":", 1)[-1], аргументы)
            )
        исход = self._адаптер().operation_status(ссылка, self._ctx())
        return self._запомнить_операцию("operation_status", исход)

    def _запомнить_операцию(self, имя: str, исход: OperationResult) -> dict[str, Any]:
        self.operations.append(исход)
        if исход.status is OperationStatusCode.OK:
            self.succeeded.add(имя)
        if исход.error_code == "NO_AVAILABILITY":
            вариант = исход.payload.get("offer_id")
            if isinstance(вариант, str):
                self.sold_out.add(вариант)
        return {
            "status": str(исход.status),
            "operation_ref": исход.operation_ref,
            "booking_state": исход.payload.get("booking_state"),
            "error": исход.error_code,
            # Подсказка на случай неизвестного исхода: повторять операцию
            # нельзя, нужно спросить статус (ТЗ 3.2.3).
            "next": (
                "Исход неизвестен. Не повторяй операцию: спроси статус по ссылке."
                if исход.status is OperationStatusCode.UNKNOWN
                else None
            ),
        }

    # ─────────────────────────── заявка ───────────────────────────

    def _создать_заявку(self, аргументы: Mapping[str, Any]) -> dict[str, Any]:
        значения = dict(аргументы.get("values") or {})
        if self.request_id is not None:
            # Заявка этого хода уже создана: второй вызов — это исправление.
            return self._изменить_заявку(
                {"request_id": str(self.request_id), "values": значения}
            )

        # Идентификатор выведен из хода (К-8): повтор доставки задачи даст тот
        # же идентификатор, и агрегат откажет сам, а не создаст вторую заявку.
        идентификатор = uuid.uuid5(
            ПРОСТРАНСТВО_ЗАЯВОК,
            f"{self.turn.dialog_id}:{self.turn.id}:create_request",
        )
        заявка = Request.new(идентификатор)
        заявка.create(
            dialog_id=str(self.turn.dialog_id),
            profile_version_id=str(self.turn.profile_version_id),
            fields=значения,
            turn_id=self.turn.id,
        )
        заявка.commit()
        self.request_id = идентификатор
        self.field_values.update(значения)
        self.succeeded.add("create_request")
        return {"request_id": str(идентификатор), "saved": sorted(значения)}

    def _изменить_заявку(self, аргументы: Mapping[str, Any]) -> dict[str, Any]:
        идентификатор = str(аргументы.get("request_id"))
        значения = dict(аргументы.get("values") or {})
        заявка = Request.load(uuid.UUID(идентификатор))
        изменения = заявка.update_fields(values=значения, turn_id=self.turn.id)
        заявка.commit()
        self.field_values.update(значения)
        self.succeeded.add("update_request")
        return {"request_id": идентификатор, "changed": sorted(изменения)}

    def _передать(self, аргументы: Mapping[str, Any]) -> dict[str, Any]:
        причина = str(аргументы.get("reason_code"))
        self.handoff_reason = причина
        return {
            "handoff": причина,
            "note": "Разговор передан сотруднику. Попрощайся и не обещай ничего.",
        }

    # ─────────────────────────── служебное ───────────────────────────

    def _адаптер(self):
        try:
            return adapters.create(
                self.profile.adapter_name, self.profile.adapter_version
            )
        except (AdapterUnavailable, ValueError) as сбой:
            raise AdapterError("ADAPTER_UNAVAILABLE", str(сбой)) from сбой

    def _ctx(self, ключ: str | None = None) -> AdapterContext:
        return AdapterContext(
            organization_id=str(self.turn.organization_id),
            profile_version_id=str(self.turn.profile_version_id),
            locale=self.locale,
            timezone=self.profile.timezone,
            currency=self.profile.currency,
            request_id=str(self.turn.id),
            idempotency_key=ключ,
        )

    def _ключ(self, операция: str, аргументы: Mapping[str, Any]) -> str:
        """Ключ идемпотентности предметной операции (К-8).

        В ключ входят организация, диалог, ход, имя операции и отпечаток
        аргументов. Повтор того же вызова в том же ходе даёт тот же ключ, а
        вызов с другими аргументами — другой: два разных варианта в одном ходе
        и должны оформляться по отдельности.
        """
        слепок = ":".join(
            f"{к}={аргументы[к]!r}" for к in sorted(аргументы) if к != "values"
        )
        отпечаток = hashlib.sha256(слепок.encode("utf-8")).hexdigest()
        сырой = (
            f"{self.turn.organization_id}:{self.turn.dialog_id}:"
            f"{self.turn.id}:{операция}:{отпечаток}"
        )
        return hashlib.sha256(сырой.encode("utf-8")).hexdigest()

    def _операции_профиля(self) -> tuple[str, ...]:
        return self.profile.operations

    def _разрешённые(self) -> tuple[str, ...]:
        """Операции, разрешённые и профилем, и текущим этапом (К-7).

        Пересечение, а не объединение: профиль говорит, что организация вообще
        умеет, этап — что уместно сейчас. Разрешено то, что прошло оба условия.
        """
        в_профиле = set(self.profile.operations)
        return tuple(
            о
            for о in stage_operations(self.profile.scenario, self.stage)
            if о in в_профиле
        )

    def _отказ(self, вызов: ToolCall, отказ: ToolRejection) -> ToolOutcome:
        logger.info(
            "Ход %s: вызов %s отклонён (%s): %s",
            self.turn.id, вызов.name, отказ.code, отказ.message,
        )
        # Отвергнутый вызов пишется в журнал наравне с удавшимся: «ассистент
        # пытался оформить, но ему не дали» и «ассистент не пытался» — разные
        # события, а по ответу клиенту они неразличимы.
        self.journal.append(
            {"name": вызов.name, "ok": False, "error": отказ.code}
        )
        return ToolOutcome(
            call_id=вызов.id,
            name=вызов.name,
            payload=отказ.as_payload(),
            rejection=отказ,
        )


# ─────────────────────────── вспомогательное ───────────────────────────


def не_служебное(ключ: str) -> bool:
    """Нужен ли признак варианта модели. Внутренние ссылки ей ни к чему."""
    return ключ not in {"slot_id"}


def _без_служебных(аргументы: Mapping[str, Any]) -> dict[str, Any]:
    return {к: з for к, з in аргументы.items() if к not in {"offer_id", "values"}}


def _деньгами(сумма: int, шкала: int, валюта: str) -> str:
    """Сумма строкой: целое в минимальных единицах превращается в читаемое.

    Преобразование здесь, а не у модели: деление на сто — это ровно та
    арифметика, в которой модель ошибается молча.
    """
    значение = Decimal(сумма).scaleb(-шкала)
    return f"{значение:.{шкала}f} {валюта}"


def _пояснение(код: str) -> str:
    """Отказ адаптера словами, понятными модели."""
    return {
        "RATE_NOT_FOUND": "Цены на этот вариант нет. Не называй сумму.",
        "NO_AVAILABILITY": "Мест нет.",
        "SOURCE_UNAVAILABLE": "Источник не ответил. Не обещай ничего.",
        "OFFER_NOT_FOUND": "Такого варианта нет. Подбери заново.",
        "INVALID_PARAMS": "Данные не подходят. Переспроси клиента.",
        "CURRENCY_MISMATCH": "Расхождение валют. Передай разговор сотруднику.",
        "OPERATION_NOT_FOUND": "Операции с такой ссылкой нет.",
        "IDEMPOTENCY_KEY_REQUIRED": "Операция не выполнена.",
    }.get(код, "Инструмент не смог выполнить запрос.")


#: Приставка ссылки на пробную операцию. По ней видно в журнале и в фактах, что
#: операции в источнике нет и не было (ADR-0025).
ПРИЗНАК_ПЕСОЧНИЦЫ = "sandbox:"


def _понарошку(ключ: str, аргументы: Mapping[str, Any]) -> OperationResult:
    """Исход изменяющей операции в песочнице: успех с пометкой.

    Почему успех, а не отказ: администратор проверяет **разговор целиком**, и
    ассистент, которому всегда отказывают, покажет не настройку, а поведение при
    сбое источника. Проверять надо то, что будет происходить у клиентов.

    Почему с пометкой `simulated`: ответ проверяется против фактов хода (К-6), и
    факт «операция выполнена» обязан нести признак того, что выполнена она
    понарошку. Иначе пробный разговор станет свидетельством в журнале проверок.

    Ссылка выводится из ключа идемпотентности, а не из случайности: повторный
    вызов с теми же аргументами обязан дать тот же ответ и в песочнице — иначе
    проверка показывает не то поведение, что будет в работе (К-8).
    """
    вариант = аргументы.get("offer_id")
    return OperationResult(
        status=OperationStatusCode.OK,
        operation_ref=f"{ПРИЗНАК_ПЕСОЧНИЦЫ}{ключ}",
        idempotency_key=ключ,
        payload={
            "simulated": True,
            "booking_state": "confirmed",
            **({"offer_id": вариант} if isinstance(вариант, str) else {}),
        },
    )
