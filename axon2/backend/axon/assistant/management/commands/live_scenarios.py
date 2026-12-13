"""Сквозной прогон сценариев на настоящей модели (критерий 60.9).

    docker compose run --rm backend python manage.py live_scenarios

Что здесь проверяется, чего не проверяет ни один из 763 тестов: поведение с
**живой** моделью. Заглушка согласна на любой контракт — её писали мы сами и под
собственный порт. Живая модель приносит то, чего заглушка не придумает: иной
формат схемы инструментов, подпись рассуждения, задержку в десятки секунд и
собственные формулировки ответа, на которых спотыкается проверка (журнал
Р-42…Р-44 — все три дефекта найдены именно так).

Раннер один на любой профиль; реплики лежат в испытательном наборе предметного
адаптера. Разделение то же, что у контрактного набора, и по той же причине:
раннер, знающий, что такое «номер» и что такое «йога», пришлось бы править при
каждом новом профиле.

Ожидаемый исход каждого сценария записан **до** прогона. Передача сотруднику —
законный исход, а не неудача: для запроса вне возможностей профиля она и есть
правильный ответ (АИ-13).

Каждый прогон тратит настоящие токены. Поэтому прогон выполняется по явной
команде, а не из тестов, и ни один тест его не зовёт.
"""

from __future__ import annotations

import importlib
import time
import uuid
from dataclasses import dataclass

from django.conf import settings
from django.core.management.base import BaseCommand

from axon.adapters.common.testkit import LiveScenario
from axon.adapters.registry import registry as adapters
from axon.assistant.models import AssistantTurn, LlmCallRecord, TurnTrace
from axon.assistant.orchestrator import conduct
from axon.assistant.services import claim_turn, enqueue_turn
from axon.clients.models import Client
from axon.core.dialog.aggregate import Dialog
from axon.core.events.models import load as load_events
from axon.core.tenancy import organization_scope, system_scope
from axon.organizations.models import Organization
from axon.profiles.services import publish

#: Исходы хода, которые сценарий может ожидать.
ИСХОД_ОТВЕТ = "done"
ИСХОД_ПЕРЕДАЧА = "handoff"

#: Причины передачи, означающие, что прогон **не состоялся**: поставщик отказал
#: или не успел. Такой исход нельзя засчитать ни в успех, ни в расхождение.
#:
#: Разница существенная, и первый живой прогон это показал: сценарий «вне
#: профиля» допускает передачу сотруднику, и отказ поставщика выглядел как
#: правильная работа — передача ведь произошла. Засчитай мы её, отчёт показывал
#: бы «совпало» ровно там, где ассистент не сказал ни слова (журнал Р-47).
ТЕХНИЧЕСКИЕ_ПРИЧИНЫ = frozenset({"provider_error", "timeout"})


@dataclass
class Итог:
    """Результат одного сценария: что ожидали, что вышло, чем подтверждено."""

    адаптер: str
    сценарий: LiveScenario
    исход: str
    причина: str
    секунды: float
    вызовов: int
    вердикт: str
    ответ: str

    @property
    def состоялся(self) -> bool:
        """Дошёл ли прогон до поведения ассистента.

        Отказ поставщика поведения не показывает: ассистент не сказал ничего, и
        назвать это ни успехом, ни ошибкой нельзя.
        """
        return self.причина not in ТЕХНИЧЕСКИЕ_ПРИЧИНЫ

    @property
    def совпало(self) -> bool:
        if not self.состоялся:
            return False
        если_исход = self.исход in self.сценарий.expected
        если_вердикт = not (
            self.сценарий.verdict_must_pass and self.вердикт == "fail"
        )
        return если_исход and если_вердикт


class Command(BaseCommand):
    help = "Прогнать сценарии на настоящей модели (критерий 60.9)"

    def add_arguments(self, parser) -> None:
        parser.add_argument(
            "--adapter",
            type=str,
            default="",
            help="Прогнать только этот адаптер (по умолчанию — все)",
        )
        parser.add_argument(
            "--only",
            type=str,
            default="",
            help="Коды сценариев через запятую, например H1,S3",
        )

    def handle(self, *args, **options) -> None:
        поставщик = getattr(settings, "AXON_LLM_PROVIDER", "fake")
        if поставщик == "fake":
            # Прогон на заглушке возможен и иногда полезен — но объявлять им
            # закрытым критерий 60.9 нельзя, и молчать об этом тоже.
            self.stdout.write(
                self.style.WARNING(
                    "Поставщик модели — заглушка. Критерий 60.9 требует живой "
                    "модели: задайте AXON_LLM_PROVIDER."
                )
            )
        self.stdout.write(f"Поставщик: {поставщик}")

        только = {к.strip() for к in options["only"].split(",") if к.strip()}
        итоги: list[Итог] = []
        # Реестр адаптеров хранит пару «имя и версия»: диалог закреплён за
        # версией профиля, и старая версия адаптера нужна, пока на ней есть
        # живые разговоры (АИ-6). Прогону нужна только свежая реализация
        # каждого имени, поэтому пары схлопываются по имени.
        for имя in sorted({запись[0] for запись in adapters.available()}):
            if options["adapter"] and имя != options["adapter"]:
                continue
            набор = _набор(имя)
            if набор is None or not набор.live_scenarios:
                self.stdout.write(f"— {имя}: сценариев живого прогона нет, пропуск")
                continue
            for сценарий in набор.live_scenarios:
                if только and сценарий.code not in только:
                    continue
                итоги.append(self._прогон(имя, набор, сценарий))

        self._отчёт(итоги)

    # ─────────────────────────── прогон ───────────────────────────

    def _прогон(self, имя: str, набор, сценарий: LiveScenario) -> Итог:
        организация = _организация(имя, сценарий.code)
        with organization_scope(str(организация.id)):
            версия = publish(набор.profile, catalog=adapters)
            набор.seed()
            карточка = Client.objects.create(full_name=f"Прогон {сценарий.code}")
            диалог = Dialog.new()
            диалог.open(
                client_id=карточка.id,
                profile_version_id=версия.id,
                channel="web",
            )
            диалог.commit()

            начало = time.monotonic()
            ход: AssistantTurn | None = None
            исход = ""
            причина = ""
            for реплика in сценарий.messages:
                # Каждая реплика — отдельный ход: именно так это и происходит в
                # живом разговоре, и именно так накапливается история.
                диалог = Dialog.load(диалог.id)
                сообщение = диалог.receive_message(text=реплика)
                диалог.commit()
                ход = enqueue_turn(
                    dialog_id=диалог.id,
                    inbound_message_id=сообщение,
                    profile_version_id=версия.id,
                )
                результат = conduct(claim_turn(ход.id))
                исход = результат.state
                причина = результат.handoff_reason or ""
                if исход != "done":
                    # Разговор, ушедший сотруднику, дальше не продолжается:
                    # продолжать его — значит проверять то, чего в работе не
                    # бывает.
                    break
            секунды = round(time.monotonic() - начало, 1)

            вызовов = LlmCallRecord.objects.filter(turn=ход).count() if ход else 0
            след = TurnTrace.objects.filter(turn=ход).first() if ход else None
            вердикт = str((след.verification or {}).get("verdict")) if след else "—"
            ответ = _последний_ответ(диалог.id)

        # Передача сотруднику — это тоже `failed` с причиной: для отчёта она
        # приводится к ожидаемому словарю, иначе сценарий «вне профиля» нечем
        # признать успешным.
        if исход != ИСХОД_ОТВЕТ and причина:
            исход = ИСХОД_ПЕРЕДАЧА
        return Итог(
            адаптер=имя,
            сценарий=сценарий,
            исход=исход,
            причина=причина,
            секунды=секунды,
            вызовов=вызовов,
            вердикт=вердикт,
            ответ=ответ,
        )

    # ─────────────────────────── отчёт ───────────────────────────

    def _отчёт(self, итоги: list[Итог]) -> None:
        self.stdout.write("")
        for итог in итоги:
            if not итог.состоялся:
                метка, стиль = "ПРОГОН НЕ СОСТОЯЛСЯ (отказ поставщика)", (
                    self.style.WARNING
                )
            elif итог.совпало:
                метка, стиль = "совпало", self.style.SUCCESS
            else:
                метка, стиль = "РАСХОЖДЕНИЕ", self.style.ERROR
            self.stdout.write(
                стиль(
                    f"[{итог.сценарий.code}] {итог.адаптер} · {итог.сценарий.kind}: "
                    f"ожидали {' или '.join(итог.сценарий.expected)}, "
                    f"вышло {итог.исход}"
                    f"{' (' + итог.причина + ')' if итог.причина else ''} — {метка}"
                )
            )
            self.stdout.write(
                f"    {итог.секунды} с · вызовов модели {итог.вызовов} · "
                f"проверка {итог.вердикт}"
            )
            if итог.сценарий.purpose:
                self.stdout.write(f"    зачем: {итог.сценарий.purpose}")
            if итог.ответ:
                self.stdout.write(f"    ответ: {итог.ответ[:220]}")
            self.stdout.write("")

        состоявшихся = [и for и in итоги if и.состоялся]
        совпавших = sum(1 for и in состоявшихся if и.совпало)
        несостоявшихся = len(итоги) - len(состоявшихся)
        строка = (
            f"Сценариев: {len(итоги)}, состоялось: {len(состоявшихся)}, "
            f"совпало с ожиданием: {совпавших}"
        )
        if несостоявшихся:
            строка += f", не состоялось из-за отказа поставщика: {несостоявшихся}"
        полный_успех = (
            состоявшихся and совпавших == len(состоявшихся) and not несостоявшихся
        )
        self.stdout.write(
            self.style.SUCCESS(строка) if полный_успех else self.style.ERROR(строка)
        )
        if несостоявшихся:
            self.stdout.write(
                self.style.WARNING(
                    "Критерий 60.9 не закрыт: часть сценариев до модели не дошла. "
                    "Повторите прогон, когда поставщик ответит."
                )
            )


def _набор(имя: str):
    """Испытательный набор адаптера. `None` — набора нет."""
    пакет = f"axon.adapters.{имя}"
    try:
        модуль = importlib.import_module(f"{пакет}.testkit")
    except ModuleNotFoundError:
        return None
    return модуль.build()


def _организация(имя: str, код: str) -> Organization:
    """Отдельная организация на каждый сценарий.

    Общая организация связала бы сценарии друг с другом: остаток, уменьшенный в
    одном, менял бы исход следующего, и прогон перестал бы быть повторяемым.
    """
    with system_scope():
        return Organization.objects.create(
            name=f"Прогон {имя} {код}",
            slug=f"live-{имя}-{код.lower()}-{uuid.uuid4().hex[:8]}",
            widget_key=uuid.uuid4().hex,
        )


def _последний_ответ(dialog_id) -> str:
    """Последнее отправленное ассистентом сообщение диалога."""
    тексты = [
        з.payload.get("text", "")
        for з in load_events(Dialog.aggregate_type, dialog_id)
        if з.event_type == "message.sent"
    ]
    return тексты[-1] if тексты else ""
