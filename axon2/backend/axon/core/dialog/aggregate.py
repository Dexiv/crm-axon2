"""Агрегат диалога (К-4, К-5, АИ-6).

Диалог закреплён за версией профиля при создании и не меняет её: диалог, начатый
на версии N, доигрывается на версии N даже после публикации новой (АИ-6). Иначе
клиенту назвали бы одну цену, а подтвердили другую.

Главное правило здесь — К-5 п. 3: после перехвата диалога сотрудником
автоматические ответы прекращаются немедленно. Оно выражено не проверкой в
обработчике, а отказом самого агрегата: команда отправки от ассистента
отклоняется, пока диалог ведёт человек.
"""

from __future__ import annotations

import uuid
from typing import Any

from axon.core.events.aggregate import Aggregate, AggregateNotFound, DomainError
from axon.core.references import ensure_belongs

# ТЗ 3.1.6: сообщения до 8 000 символов, превышение возвращает ошибку.
# Это предел системы; профиль может задать меньший (К-1, assistant.max_message_chars).
MAX_MESSAGE_CHARS = 8_000

# К-4.2: закрытый перечень причин передачи сотруднику.
HANDOFF_REASONS = frozenset(
    {
        "max_corrections",
        "missing_data",
        "out_of_scope",
        "provider_error",
        "timeout",
        "client_request",
    }
)


class Dialog(Aggregate):
    aggregate_type = "dialog"

    def _init_state(self) -> None:
        self.client_id: str | None = None
        self.profile_version_id: str | None = None
        # Пробный разговор по снимку черновика (К-2 п. 6, ADR-0025).
        self.is_sandbox: bool = False
        self.channel: str | None = None
        self.assigned_to_human: str | None = None
        self.handoff_reason: str | None = None
        self.closed = False
        self.message_count = 0

    @property
    def led_by_human(self) -> bool:
        return self.assigned_to_human is not None

    # ─────────────────────────── команды ───────────────────────────

    def open(
        self,
        *,
        client_id: str,
        profile_version_id: str,
        channel: str,
        actor: dict[str, Any] | None = None,
        is_sandbox: bool = False,
    ) -> None:
        if self.exists:
            raise DomainError("Диалог уже открыт")
        # Карточка клиента обязана принадлежать этой организации (ISO-06).
        ensure_belongs("client", client_id, field="/client_id")
        # Версия профиля — тоже ссылка: диалог закрепляется за ней (К-2 п. 4), и
        # доигрываться он будет именно по ней (АИ-6). Версия чужой организации
        # означала бы разговор по чужой настройке — с чужим ассортиментом и
        # чужими ценами (журнал Р-24, закрыто).
        ensure_belongs(
            "profile_version", profile_version_id, field="/profile_version_id"
        )
        self._emit(
            "dialog.opened",
            {
                "client_id": str(client_id),
                "profile_version_id": str(profile_version_id),
                "channel": channel,
                # Признак песочницы пишется в событие явным полем, а не
                # выводится из того, куда указывает ссылка (ADR-0025). Вывод
                # означал бы, что отчётность, чтобы отделить пробные разговоры
                # от настоящих, обязана при каждом чтении заглядывать в таблицу
                # снимков.
                "is_sandbox": bool(is_sandbox),
            },
            actor=actor or {"kind": "client"},
        )

    def receive_message(
        self,
        *,
        text: str,
        external_id: str | None = None,
        actor: dict[str, Any] | None = None,
    ) -> uuid.UUID:
        self._require_open()
        self._check_length(text)
        message_id = uuid.uuid4()
        self._emit(
            "message.received",
            {
                "message_id": str(message_id),
                "text": text,
                "external_id": external_id,
            },
            actor=actor or {"kind": "client"},
        )
        return message_id

    def send_assistant_message(
        self, *, text: str, turn_id: uuid.UUID | None = None
    ) -> uuid.UUID:
        """Ответ ассистента.

        Отклоняется, если диалог ведёт сотрудник (К-5 п. 3). Проверка стоит здесь,
        а не в обработчике, потому что путей отправки может быть несколько, и в
        прежней системе один из них проверку обошёл.
        """
        self._require_open()
        if self.led_by_human:
            raise DomainError(
                "Диалог ведёт сотрудник: автоматические ответы остановлены (К-5 п. 3)"
            )
        self._check_length(text)
        message_id = uuid.uuid4()
        self._emit(
            "message.sent",
            {"message_id": str(message_id), "text": text, "author": "assistant"},
            actor={"kind": "assistant"},
            causation_id=turn_id,
        )
        return message_id

    def send_staff_message(self, *, text: str, user_id: str) -> uuid.UUID:
        self._require_open()
        if self.assigned_to_human != str(user_id):
            raise DomainError(
                "Отправлять может только сотрудник, который ведёт диалог"
            )
        self._check_length(text)
        message_id = uuid.uuid4()
        self._emit(
            "message.sent",
            {"message_id": str(message_id), "text": text, "author": "staff"},
            actor={"kind": "staff", "user_id": str(user_id)},
        )
        return message_id

    def take_over(self, *, user_id: str) -> None:
        """Перехват диалога сотрудником (К-5).

        Повторный перехват тем же сотрудником безвреден и события не порождает:
        иначе повтор нажатия кнопки плодил бы записи в журнале.
        """
        self._require_open()
        if self.assigned_to_human == str(user_id):
            return
        # Перехватить диалог может только сотрудник этой организации (RBAC-09).
        # Проверка после отсечения повтора: у уже ведущего она пройдена, и
        # повторное нажатие кнопки не стоит лишнего запроса к базе.
        ensure_belongs("user", user_id, field="/user_id")
        if self.led_by_human:
            raise DomainError("Диалог уже ведёт другой сотрудник")
        self._emit(
            "dialog.taken",
            {"user_id": str(user_id)},
            actor={"kind": "staff", "user_id": str(user_id)},
        )

    def release(self, *, user_id: str) -> None:
        self._require_open()
        if self.assigned_to_human != str(user_id):
            raise DomainError("Вернуть диалог ассистенту может только ведущий сотрудник")
        self._emit(
            "dialog.released",
            {"user_id": str(user_id)},
            actor={"kind": "staff", "user_id": str(user_id)},
        )

    def handoff(self, *, reason_code: str, turn_id: uuid.UUID | None = None) -> None:
        """Передача диалога сотруднику ассистентом (К-4.2)."""
        self._require_open()
        if reason_code not in HANDOFF_REASONS:
            raise DomainError(
                f"Причина {reason_code!r} не входит в перечень К-4.2. "
                f"Расширение перечня — только новым ADR."
            )
        if self.led_by_human:
            return
        self._emit(
            "dialog.handoff",
            {"reason_code": reason_code},
            actor={"kind": "assistant"},
            causation_id=turn_id,
        )

    def assistant_started(self, *, turn_id: uuid.UUID) -> None:
        """Ход ассистента начат (К-4.1, событие `assistant.working`).

        Событие журнала, а не мимолётное уведомление, и это не перестраховка:
        канал доставляет клиенту именно события диалога, и индикация «ответ
        готовится» после переподключения браузера обязана догнаться так же, как
        сообщения. Мимолётное уведомление при обрыве связи потерялось бы, и
        клиент остался бы смотреть на пустой экран, не зная, ждут его или нет.
        """
        self._require_open()
        self._emit(
            "assistant.working",
            {"turn_id": str(turn_id)},
            actor={"kind": "assistant"},
            causation_id=turn_id,
        )

    def assistant_timed_out(self, *, turn_id: uuid.UUID) -> None:
        """Срок хода истёк (К-4.1, событие `assistant.timeout`, ТЗ 3.4.2).

        Клиент узнаёт о задержке не позднее 5 с после срабатывания лимита —
        отсюда и отдельное событие: молчание в ответ на вопрос выглядит для
        человека одинаково и при работе, и при отказе.
        """
        self._require_open()
        self._emit(
            "assistant.timeout",
            {"turn_id": str(turn_id)},
            actor={"kind": "assistant"},
            causation_id=turn_id,
        )

    def close(self) -> None:
        self._require_open()
        self._emit("dialog.closed", {}, actor={"kind": "system"})

    # ─────────────────────────── применение ───────────────────────────

    def _apply_dialog_opened(self, payload: dict[str, Any]) -> None:
        self.client_id = payload["client_id"]
        self.profile_version_id = payload["profile_version_id"]
        self.channel = payload["channel"]
        # `get`, а не `[]`: события, записанные до появления песочницы, этого
        # поля не имеют, а журнал неизменяем — дописать их нельзя и не нужно.
        self.is_sandbox = bool(payload.get("is_sandbox", False))

    def _apply_message_received(self, payload: dict[str, Any]) -> None:
        self.message_count += 1

    def _apply_message_sent(self, payload: dict[str, Any]) -> None:
        self.message_count += 1

    def _apply_dialog_taken(self, payload: dict[str, Any]) -> None:
        self.assigned_to_human = payload["user_id"]
        self.handoff_reason = None

    def _apply_dialog_released(self, payload: dict[str, Any]) -> None:
        self.assigned_to_human = None

    def _apply_assistant_working(self, payload: dict[str, Any]) -> None:
        # Состояния диалога эти два события не меняют: они говорят о ходе, а не
        # о разговоре. Обработчики есть, потому что событие без обработчика
        # агрегат восстановить не сможет, а канал — не разошлёт.
        return None

    def _apply_assistant_timeout(self, payload: dict[str, Any]) -> None:
        return None

    def _apply_dialog_handoff(self, payload: dict[str, Any]) -> None:
        self.handoff_reason = payload["reason_code"]

    def _apply_dialog_closed(self, payload: dict[str, Any]) -> None:
        self.closed = True

    # ─────────────────────────── вспомогательное ───────────────────────────

    def _require_open(self) -> None:
        # Пустой агрегат — это либо несуществующий диалог, либо диалог чужой
        # организации: его события отфильтрованы, и свёртка даёт то же самое.
        # Поэтому отдельный тип ошибки, который наружу станет 404, а не 409
        # (К-10, ADR-0021): 409 сообщил бы, что объект есть.
        if not self.exists:
            raise AggregateNotFound("Диалог не открыт")
        if self.closed:
            raise DomainError("Диалог закрыт")

    @staticmethod
    def _check_length(text: str) -> None:
        if len(text) > MAX_MESSAGE_CHARS:
            raise DomainError(
                f"Сообщение длиннее {MAX_MESSAGE_CHARS} символов (ТЗ 3.1.6)"
            )
