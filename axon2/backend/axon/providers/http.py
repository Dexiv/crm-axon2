"""Доставка запроса поставщику по HTTP (задача R4-60-02).

Общая для всех поставщиков, работающих по сети: внешних API двое (ADR-0003), и
второй ходит по той же сети, что первый. Шов, вынесенный в пакет поставщиков, а
не в пакет одного из них, — это разница между «второй поставщик пользуется
общим» и «второй поставщик импортирует из первого».

Отдельный шов, а не вызов `urlopen` внутри поставщика. Причина та же, что у
источника предметного адаптера: контрактный набор обязан проверить поведение при
шести видах отказа — таймаут, недоступность, 429, 5xx, нечитаемый ответ, отказ
по правилам поставщика, — а без шва эти проверки пришлось бы гонять по
настоящему API. Тест, обращающийся к настоящему API ради проверки таймаута,
стоит денег и не воспроизводится.

**Зависимостей не добавлено нарочно.** Отправка идёт стандартной библиотекой:
один POST с телом JSON не стоит новой строки в `requirements.txt`, а ADR-0004
фиксирует состав стека. Цена решения названа честно: `urllib` не умеет задавать
срок соединения и срок чтения по отдельности — он задаёт один общий. Для
бюджета хода (К-4) важен именно общий срок, поэтому сейчас этого достаточно;
понадобится раздельный — это отдельная зависимость и отдельное решение, а не
тихая правка. Записано в журнал расхождений.
"""

from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Callable

from axon.providers import errors

#: Ответ доставки: код состояния HTTP и тело. Тело приходит байтами, потому что
#: разбор — дело поставщика: доставка не знает, что считать правильным ответом.
HttpReply = tuple[int, bytes]

#: Чем поставщик отправляет запрос. Подменяется в тестах.
Transport = Callable[[str, dict, float, dict], HttpReply]


class TransportTimeout(RuntimeError):
    """Срок ожидания истёк. Запрос мог дойти до поставщика."""


class TransportUnreachable(RuntimeError):
    """Соединение не установлено. До поставщика запрос не дошёл."""


@dataclass(frozen=True)
class UrllibTransport:
    """Доставка стандартной библиотекой."""

    def __call__(
        self, url: str, payload: dict, timeout_s: float, headers: dict
    ) -> HttpReply:
        тело = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        запрос = urllib.request.Request(
            url,
            data=тело,
            headers={"Content-Type": "application/json", **headers},
            method="POST",
        )
        try:
            with urllib.request.urlopen(запрос, timeout=timeout_s) as ответ:
                return ответ.status, ответ.read()
        except urllib.error.HTTPError as ошибка:
            # Код состояния здесь — ответ поставщика, а не сбой доставки: 429 и
            # 5xx разбираются по-разному, и склеить их в «недоступен» нельзя.
            return ошибка.code, ошибка.read()
        except socket.timeout as ошибка:
            raise TransportTimeout(str(ошибка)) from ошибка
        except urllib.error.URLError as ошибка:
            # `URLError` накрывает и отказ разрешения имени, и отказ соединения,
            # и истёкший срок. Срок отделяется по причине: для хода разница
            # существенна — запрос мог дойти.
            if isinstance(ошибка.reason, socket.timeout):
                raise TransportTimeout(str(ошибка.reason)) from ошибка
            raise TransportUnreachable(str(ошибка.reason)) from ошибка
        except (TimeoutError, OSError) as ошибка:
            raise TransportUnreachable(str(ошибка)) from ошибка


def код_отказа(код: int) -> str | None:
    """Код отказа по состоянию HTTP. `None` — ответ получен.

    Общий для сетевых поставщиков: состояния HTTP задаёт не поставщик, а
    протокол, и разбирать их по-своему в каждой реализации значило бы иметь два
    несогласных мнения о том, что такое 429.
    """
    if 200 <= код < 300:
        return None
    if код == 429:
        return errors.MODEL_RATE_LIMIT
    if код in (401, 403):
        return errors.MODEL_AUTH
    if код == 404:
        # Модели с таким именем у поставщика нет. Чинится настройкой, а не
        # повтором и не правкой разбора.
        return errors.MODEL_NOT_FOUND
    if 500 <= код < 600:
        return errors.MODEL_SERVER_ERROR
    # Прочие четырёхсотые — несогласие поставщика с самим запросом: повтор его
    # не исправит, и это именно расхождение формата, а не неполадка.
    return errors.MODEL_BAD_RESPONSE
