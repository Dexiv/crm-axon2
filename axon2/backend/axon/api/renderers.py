"""Как DRF отдаёт ответы, которые не JSON (ADR-0002, канал событий).

Зачем это понадобилось. Канал реального времени отдаёт поток `text/event-stream`,
и браузер, открывая его через `EventSource`, шлёт ровно такой заголовок
`Accept`. DRF подбирает отображение по этому заголовку **до** вызова метода, и
при единственном зарегистрированном JSON-отображении отвечал `406 Not
Acceptable` — то есть канал не открывался вовсе, а вместе с ним не работали ни
веб-чат, ни лента рабочего места.

Проверки этого не ловили: тестовый клиент не шлёт `Accept`, и подбор отображения
останавливался на JSON. Дефект виден только настоящему браузеру — найден
прокликиванием 14.12.2026, журнал Р-65.

Само тело потока сюда не попадает: `channel.stream` возвращает
`StreamingHttpResponse` мимо отображений. Отображение нужно для двух вещей:
чтобы подбор по `Accept` прошёл, и чтобы отказ (401, 404) всё же получил тело.
"""

from __future__ import annotations

import json

from rest_framework.renderers import BaseRenderer


class EventStreamRenderer(BaseRenderer):
    """Отображение для `text/event-stream`.

    Тело отказа остаётся JSON (К-10 требует единого формата ошибок): меняется
    только заголовок типа, а его `EventSource` при неуспешном коде не читает.
    """

    media_type = "text/event-stream"
    format = "event-stream"
    charset = "utf-8"

    def render(self, data, accepted_media_type=None, renderer_context=None) -> bytes:
        if data is None:
            return b""
        return json.dumps(data, ensure_ascii=False).encode("utf-8")
