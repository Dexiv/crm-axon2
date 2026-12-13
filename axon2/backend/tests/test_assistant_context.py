"""Сборка контекста хода (задачи R4-60-05, R4-60-06).

Набор чистый: базы данных ему не нужно, потому что сборщик контекста не
обращается ни к базе, ни к сети. Это не только быстро — это ещё и условие
воспроизводимости: тот же вход даёт тот же запрос к модели, а значит прогоны
можно сравнивать.

Два свойства проверяются особенно внимательно, потому что ломаются молча:

* **системная инструкция не усекается никогда.** Усечённая инструкция — это
  ассистент без части правил, и заметить это можно только по странному ответу;
* **текст клиента не попадает в инструкцию.** Строка, попавшая в неё, получает
  силу правила (АИ-12).
"""

from __future__ import annotations

from axon.assistant.context import (
    MAX_HISTORY_CHARS,
    MAX_HISTORY_MESSAGES,
    MAX_MESSAGE_CHARS,
    ПОМЕТКА_УСЕЧЕНИЯ,
    DialogMessage,
    build_messages,
    build_system_instruction,
)
from axon.core.ports.llm_provider import Role


def история(сколько: int, текст: str = "сообщение") -> list[DialogMessage]:
    return [
        DialogMessage(author="client" if н % 2 == 0 else "assistant", text=f"{текст} {н}")
        for н in range(сколько)
    ]


def test_инструкция_собрана_из_профиля_и_кода():
    инструкция = build_system_instruction(
        company_name="ОсОО «Пример»",
        services=[("std_room", "Стандартный номер")],
        style_hint="Обращайтесь на «вы»",
        currency="KGS",
    )
    assert "ОсОО «Пример»" in инструкция
    assert "Стандартный номер" in инструкция
    assert "KGS" in инструкция
    # Пожелание стиля стоит ПОСЛЕ правил: настройка организации не вправе их
    # отменять, а модель чувствительна к порядку.
    assert инструкция.index("Правила") < инструкция.index("Обращайтесь")


def test_в_инструкции_нет_места_для_текста_клиента():
    """АИ-12 держится устройством подписи, а не внимательностью: передать текст
    клиента в инструкцию попросту нечем."""
    поля = build_system_instruction.__code__.co_varnames[
        : build_system_instruction.__code__.co_argcount
        + build_system_instruction.__code__.co_kwonlyargcount
    ]
    assert set(поля) == {
        "company_name",
        "services",
        "style_hint",
        "locale",
        "currency",
    }


def test_длинная_история_укладывается_в_бюджет():
    """Двести сообщений — обычный разговор за неделю, а не выдуманный случай."""
    сообщения = build_messages(история(200))

    assert len(сообщения) <= MAX_HISTORY_MESSAGES
    assert sum(len(с.content) for с in сообщения) <= MAX_HISTORY_CHARS


def test_усечение_идёт_от_старых_сообщений():
    """Ближайшие к вопросу сообщения нужны ответу больше, чем вчерашние."""
    сообщения = build_messages(история(200))
    assert сообщения[-1].content.endswith("199")
    assert all("сообщение 0" != с.content for с in сообщения)


def test_длинное_сообщение_усекается_с_пометкой():
    """Молчаливое усечение выглядит как оборванная мысль клиента."""
    длинное = "а" * (MAX_MESSAGE_CHARS * 2)
    сообщения = build_messages([DialogMessage(author="client", text=длинное)])

    assert len(сообщения[0].content) == MAX_MESSAGE_CHARS
    assert сообщения[0].content.endswith(ПОМЕТКА_УСЕЧЕНИЯ)


def test_реплика_сотрудника_помечена_и_не_выдаётся_за_клиентскую():
    """Иначе модель отвечала бы на собственную же сторону разговора."""
    сообщения = build_messages(
        [
            DialogMessage(author="client", text="Вопрос"),
            DialogMessage(author="staff", text="Отвечаю"),
        ]
    )
    assert сообщения[0].role is Role.USER
    assert сообщения[1].role is Role.ASSISTANT
    assert сообщения[1].content.startswith("[сотрудник]")


def test_сборка_повторяема():
    """Тот же вход — тот же запрос к модели, иначе прогоны несравнимы (ТЗ 6.1)."""
    вход = история(100)
    assert build_messages(вход) == build_messages(вход)
