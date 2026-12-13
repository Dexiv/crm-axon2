"""Агрегат заявки (ТЗ 3.1.2, ADR-0014).

История переходов между статусами, которую требует ТЗ 3.1.2, не хранится отдельной
таблицей: она и есть выборка событий заявки. Поэтому рассогласование между статусом
и его историей невозможно — это не два источника, а один.

Ключевое правило из ADR-0014: поля, участвовавшие в успешной предметной операции,
становятся неизменяемыми. Их изменение — это уже не правка заявки, а отмена
подтверждённой операции и повторное оформление, то есть обязательства перед клиентом
и перед внешней службой. Такое решение остаётся за человеком, поэтому агрегат
отказывает, а диалог уходит сотруднику.

Какие именно поля участвовали в расчёте, ядро не знает и знать не должно (АИ-1):
их перечень возвращает предметный адаптер вместе с результатом операции.
"""

from __future__ import annotations

import uuid
from typing import Any

from axon.core.events.aggregate import Aggregate, AggregateNotFound, DomainError
from axon.core.references import ensure_belongs


class Status:
    NEW = "new"
    IN_PROGRESS = "in_progress"
    WAITING_CLIENT = "waiting_client"
    DONE = "done"
    CANCELLED = "cancelled"

    ALL = (NEW, IN_PROGRESS, WAITING_CLIENT, DONE, CANCELLED)
    # Завершённые статусы: из них переходов нет.
    FINAL = (DONE, CANCELLED)


# Допустимые переходы. Предложение роли R2, вынесено на согласование (вопрос В-04
# журнала расхождений): считается ли создание заявки сменой статуса.
TRANSITIONS: dict[str, tuple[str, ...]] = {
    Status.NEW: (Status.IN_PROGRESS, Status.CANCELLED),
    Status.IN_PROGRESS: (Status.WAITING_CLIENT, Status.DONE, Status.CANCELLED),
    Status.WAITING_CLIENT: (Status.IN_PROGRESS, Status.CANCELLED),
    Status.DONE: (),
    Status.CANCELLED: (),
}


class Request(Aggregate):
    aggregate_type = "request"

    def _init_state(self) -> None:
        self.dialog_id: str | None = None
        self.profile_version_id: str | None = None
        self.status: str = Status.NEW
        self.fields: dict[str, Any] = {}
        self.locked_fields: set[str] = set()
        self.assignee_id: str | None = None

    # ─────────────────────────── команды ───────────────────────────

    def create(
        self,
        *,
        dialog_id: str,
        profile_version_id: str,
        fields: dict[str, Any],
        actor: dict[str, Any] | None = None,
        turn_id: uuid.UUID | None = None,
    ) -> None:
        if self.exists:
            raise DomainError("Заявка уже создана")
        # Диалог обязан существовать в этой организации: заявка возникает из
        # диалога, а не наоборот (ISO-06). Без проверки в заявку организации A
        # записывался идентификатор диалога организации B.
        ensure_belongs("dialog", dialog_id, field="/dialog_id")
        # Та же проверка, что и у диалога: заявка хранит версию профиля, по
        # которой её поля собраны, и версия чужой организации сделала бы набор
        # полей заявки бессмысленным (журнал Р-24, закрыто).
        ensure_belongs(
            "profile_version", profile_version_id, field="/profile_version_id"
        )
        self._emit(
            "request.created",
            {
                "dialog_id": str(dialog_id),
                "profile_version_id": str(profile_version_id),
                "fields": dict(fields),
            },
            actor=actor or {"kind": "assistant"},
            causation_id=turn_id,
        )

    def update_fields(
        self,
        *,
        values: dict[str, Any],
        actor: dict[str, Any] | None = None,
        turn_id: uuid.UUID | None = None,
    ) -> dict[str, Any]:
        """Изменить значения полей заявки (ADR-0014).

        Возвращает список фактически изменённых полей. Значения, совпадающие с
        текущими, событием не становятся: иначе исправление клиента «не с двадцатого,
        а с двадцать первого» порождало бы запись и для неизменившихся полей, и
        история перестала бы отвечать на вопрос, что именно он поправил.
        """
        self._require_active()

        locked = sorted(set(values) & self.locked_fields)
        if locked:
            raise DomainError(
                f"Поля {', '.join(locked)} зафиксированы успешной операцией и не "
                f"изменяются ассистентом (ADR-0014). Нужна отмена и новое оформление, "
                f"решение принимает сотрудник."
            )

        changes = {
            code: {"from": self.fields.get(code), "to": value}
            for code, value in values.items()
            if self.fields.get(code) != value
        }
        if not changes:
            return {}

        self._emit(
            "request.fields_updated",
            {"changes": changes},
            actor=actor or {"kind": "assistant"},
            causation_id=turn_id,
        )
        return changes

    def change_status(
        self,
        *,
        to: str,
        actor: dict[str, Any] | None = None,
    ) -> None:
        if to not in Status.ALL:
            raise DomainError(f"Неизвестный статус {to!r}")
        if not self.exists:
            raise AggregateNotFound("Заявка не создана")
        if to == self.status:
            return
        allowed = TRANSITIONS[self.status]
        if to not in allowed:
            raise DomainError(
                f"Переход {self.status} → {to} не разрешён. "
                f"Допустимо: {', '.join(allowed) or 'ничего, статус завершённый'}"
            )
        self._emit(
            "request.status_changed",
            {"from": self.status, "to": to},
            actor=actor or {"kind": "staff"},
        )

    def lock_fields(
        self,
        *,
        codes: list[str],
        operation_ref: str,
        actor: dict[str, Any] | None = None,
    ) -> None:
        """Зафиксировать поля после успешной предметной операции (ADR-0014).

        Перечень полей приходит параметром от предметного адаптера: какие значения
        участвовали в расчёте, относится к предметной области, а не к ядру (АИ-1).
        """
        self._require_active()
        new = sorted(set(codes) - self.locked_fields)
        if not new:
            return
        self._emit(
            "request.fields_locked",
            {"codes": new, "operation_ref": str(operation_ref)},
            actor=actor or {"kind": "system"},
        )

    def assign(self, *, user_id: str, actor: dict[str, Any] | None = None) -> None:
        self._require_active()
        if self.assignee_id == str(user_id):
            return
        # Ответственным может стать только сотрудник этой организации (RBAC-09).
        # Проверка после отсечения повтора: у уже назначенного она пройдена.
        ensure_belongs("user", user_id, field="/user_id")
        self._emit(
            "request.assigned",
            {"user_id": str(user_id)},
            actor=actor or {"kind": "staff"},
        )

    # ─────────────────────────── применение ───────────────────────────

    def _apply_request_created(self, payload: dict[str, Any]) -> None:
        self.dialog_id = payload["dialog_id"]
        self.profile_version_id = payload["profile_version_id"]
        self.fields = dict(payload.get("fields") or {})
        self.status = Status.NEW

    def _apply_request_fields_updated(self, payload: dict[str, Any]) -> None:
        for code, change in payload["changes"].items():
            self.fields[code] = change["to"]

    def _apply_request_status_changed(self, payload: dict[str, Any]) -> None:
        self.status = payload["to"]

    def _apply_request_fields_locked(self, payload: dict[str, Any]) -> None:
        self.locked_fields.update(payload["codes"])

    def _apply_request_assigned(self, payload: dict[str, Any]) -> None:
        self.assignee_id = payload["user_id"]

    # ─────────────────────────── вспомогательное ───────────────────────────

    def _require_active(self) -> None:
        if not self.exists:
            raise AggregateNotFound("Заявка не создана")
        if self.status in Status.FINAL:
            raise DomainError(f"Заявка в завершённом статусе {self.status}")
