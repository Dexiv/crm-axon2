"""Выгрузка и загрузка профиля (К-1.3, критерий 60.4).

Два маршрута, и оба — только администратору организации. Причина не в
осторожности вообще, а в том, что именно отдаёт выгрузка: это полная настройка
организации — какие услуги, какие поля собираются у клиента, по какому сценарию
работает ассистент. Для конкурента это готовая копия, и сотрудник, которому
открыт список заявок, доступа к ней иметь не должен (EXP-07).

Выгрузка отдаётся как файл, а не как тело ответа «на посмотреть»: человек её
сохраняет и пересылает, и имя файла с номером версии избавляет от «export (3).json»
на третий раз.

Загрузка создаёт **черновик**. Публикация идёт обычным путём, со всеми
проверками: маршрут, создающий версию, был бы вторым путём публикации — и
обходил бы то, что проверяет первый.
"""

from __future__ import annotations

import json
import math
from typing import Any

from rest_framework import status
from rest_framework.exceptions import NotFound, ValidationError

from axon.core.events.aggregate import DomainError
from rest_framework.response import Response
from rest_framework.views import APIView

from axon.api.errors import ProfileNotPublishable
from axon.api.views import ByPolicy
from axon.core.profile.preview import build_preview
from axon.core.profile.publishable import check_publishable
from axon.profiles import services

#: Сколько знаков принимается в загружаемом документе.
#:
#: Предел нужен до разбора JSON, а не после: разбор документа на сотню мегабайт
#: съест память до того, как кто-либо успеет сказать «слишком большой». Значение
#: с запасом к пределу профиля (200 полей, описания до 4000 знаков).
ПРЕДЕЛ_ЗАГРУЗКИ = 2 * 1024 * 1024


class ProfileExportView(APIView):
    """Выгрузить опубликованную версию профиля."""

    permission_classes = [ByPolicy]

    def get(self, request):
        номер = request.query_params.get("version")
        if номер is not None:
            try:
                номер = int(номер)
            except (TypeError, ValueError):
                raise ValidationError({"version": "Ожидается номер версии, целое"})

        try:
            документ = services.export_profile(number=номер)
        except services.ExportBlocked as отказ:
            # Сканер нашёл в профиле похожее на секрет. Это `400`, а не `500`:
            # ошибка в данных организации, и администратор может её исправить —
            # но только если увидит причину. Без этой ветки отказ выходил бы
            # общей внутренней ошибкой, то есть выглядел бы как сбой сервера
            # (найдено ревью). Сообщение значения не содержит.
            raise ValidationError({"profile": str(отказ)}) from отказ
        except services.VersionNotFound as отказ:
            if номер is not None:
                # Запрошен конкретный номер, которого нет, — объекта выгрузки
                # не существует. Именно `404`, а не `400`: номер сам по себе
                # правильный, его просто нет в этой организации. И не чужая
                # версия с тем же номером: номера сквозные **внутри**
                # организации, и первая версия есть у каждой.
                raise NotFound(str(отказ)) from отказ
            # Номер не указан, а публиковать ещё нечего. Это состояние, а не
            # ошибка запроса: исправляется публикацией, и мастеру надо сказать
            # именно это, а не «неверный параметр».
            raise DomainError(
                "Профиль организации ещё не опубликован: выгружать нечего"
            ) from отказ

        ответ = Response(документ)
        # В имени — номер версии, а не версия схемы: схема одна и та же у всех
        # выгрузок, и файлы складывались бы в «profile (3).json».
        номер_версии = документ["_export"].get("version") or 0
        ответ["Content-Disposition"] = (
            f'attachment; filename="profile-v{номер_версии}.json"'
        )
        # Полная настройка организации не должна оседать в кэшах по пути к
        # человеку — ни в браузере, ни на промежуточном узле.
        ответ["Cache-Control"] = "no-store"
        return ответ


class ProfileImportView(APIView):
    """Загрузить выгрузку профиля и сделать из неё черновик."""

    permission_classes = [ByPolicy]

    def post(self, request):
        # Номер правки читается первым: мусорное значение отвергается, не
        # заставляя разбирать весь документ.
        правка = _номер_правки(request)
        документ = _тело(request)
        try:
            # Каталог адаптеров берут службы профиля: обработчику по АИ-3
            # нельзя видеть ни адаптеры, ни поставщиков модели.
            черновик = services.import_profile(
                документ, user=request.user, expected_revision=правка
            )
        except services.ImportRejected as отказ:
            # Отказ импорта — это отказ данных, а не конфликт состояния: файл
            # не подходит сам по себе, и повтор его не исправит.
            raise ValidationError({"profile": str(отказ)}) from отказ
        except services.DraftConflict as отказ:
            # Черновик организации уже кем-то правится. Затереть его импортом
            # значило бы потерять чужую работу молча. Это `409`, а не `400`:
            # с файлом всё в порядке, не в порядке состояние — и человеку надо
            # показать чужие изменения, а не ошибку в запросе.
            raise DomainError(str(отказ)) from отказ

        return Response(
            {"draft_id": str(черновик.id), "revision": черновик.revision},
            status=status.HTTP_201_CREATED,
        )


def _тело(request) -> dict:
    """Документ из запроса: либо JSON тела, либо приложенный файл.

    Файл поддержан потому, что выгрузка — это файл: человек получил его,
    сохранил и загружает обратно тем же файлом. Заставлять его открывать JSON и
    копировать содержимое в поле формы — способ получить обрезанный буфер
    обмена вместо профиля.
    """
    загруженный = request.FILES.get("file")
    if загруженный is not None:
        if загруженный.size > ПРЕДЕЛ_ЗАГРУЗКИ:
            raise ValidationError({"file": "Файл больше допустимого размера"})
        try:
            # `utf-8-sig` вместо `utf-8`: Блокнот на Windows оставляет в начале
            # файла метку порядка байтов, и обычный разбор спотыкается о неё —
            # человек при этом видит «это не JSON» на вполне годном файле.
            текст = загруженный.read().decode("utf-8-sig")
            return _без_бесконечностей(json.loads(текст, parse_constant=_не_число))
        except (ValueError, UnicodeDecodeError) as отказ:
            raise ValidationError({"file": "Это не документ JSON в UTF-8"}) from отказ
        except RecursionError as отказ:
            # Глубоко вложенный документ: разбор упирается в предел рекурсии, и
            # без этой ветки администратор получил бы `500` на негодном файле.
            raise ValidationError(
                {"file": "Документ вложен слишком глубоко"}
            ) from отказ

    try:
        данные = request.data
    except RecursionError as отказ:
        raise ValidationError({"profile": "Документ вложен слишком глубоко"}) from отказ
    if not isinstance(данные, dict):
        raise ValidationError({"profile": "Ожидался объект JSON"})
    return _без_бесконечностей(данные)


def _номер_правки(request) -> int | None:
    """Номер правки черновика, который загружающий видел перед загрузкой.

    Нужен потому, что импорт **заменяет** черновик организации. У действующей
    организации черновик обычно есть, и запись вслепую затёрла бы чужую работу
    молча. Номер правки — то же согласие, что и в мастере: «я видел вот это и
    заменяю именно это».
    """
    сырой = (
        request.data.get("expected_revision") if hasattr(request.data, "get") else None
    )
    if сырой is None:
        return None
    # `bool` — подкласс `int`, и `true` из JSON превратился бы в правку №1.
    # `OverflowError` приходит от бесконечности: `int(inf)` её поднимает, и без
    # этой ветки негодное значение давало бы `500` (найдено повторным ревью).
    if isinstance(сырой, bool):
        raise ValidationError({"expected_revision": "Ожидается номер правки, целое"})
    try:
        return int(сырой)
    except (TypeError, ValueError, OverflowError) as отказ:
        raise ValidationError(
            {"expected_revision": "Ожидается номер правки, целое"}
        ) from отказ


def _не_число(значение: str):
    """Отвергнуть `NaN` и `Infinity`, записанные словами.

    Разбор DRF их не принимает, а `json.loads` принимает — и тогда две ветки
    приёма ведут себя по-разному (найдено ревью). Дальше такое значение дошло бы
    до базы и дало бы `500` вместо внятного отказа.
    """
    raise ValidationError({"profile": f"Недопустимое значение {значение}"})


def _без_бесконечностей(узел: Any) -> Any:
    """Проверить, что в документе нет бесконечностей, и вернуть его как есть.

    Одного `parse_constant` мало: слово `Infinity` он перехватывает, а запись
    `1e999` даёт бесконечность обычным разбором числа — в обеих ветках приёма
    (найдено повторным ревью). До базы такое значение доходит и кончается `500`
    вместо понятного отказа.

    Проверка — обход, а не преобразование: документ возвращается тот же.
    Подменять значение нельзя, иначе профиль примут изменённым.
    """
    if isinstance(узел, float) and not math.isfinite(узел):
        raise ValidationError(
            {"profile": "Недопустимое числовое значение: бесконечность"}
        )
    if isinstance(узел, dict):
        for значение in узел.values():
            _без_бесконечностей(значение)
    elif isinstance(узел, (list, tuple)):
        for значение in узел:
            _без_бесконечностей(значение)
    return узел


# ─────────────────────────── мастер настройки ───────────────────────────


class ProfileSchemaView(APIView):
    """Схема профиля: единственный источник правил формы (К-1, ADR-0019).

    Мастер строит формы по ней, а не по своей копии. Вторая копия на фронтенде
    означала бы, что правила расходятся молча: сервер отвергает то, что форма
    приняла, и человек видит отказ там, где всё заполнил верно.
    """

    permission_classes = [ByPolicy]

    def get(self, request):
        from axon.core.profile.schema_builder import build

        ответ = Response(build())
        # Схема меняется только с кодом, поэтому её можно держать в кэше
        # браузера: мастер запрашивает её на каждом открытии.
        ответ["Cache-Control"] = "private, max-age=300"
        return ответ


class ProfileDraftView(APIView):
    """Черновик профиля: чтение и сохранение (ТЗ 3.1.3).

    Сохранение **не требует полноты**: мастер идёт по шагам, и отказ сохранить
    на третьем шаге из шести означал бы потерю введённого. Полнота проверяется
    при публикации, а до неё — предпросмотром, по просьбе человека.
    """

    permission_classes = [ByPolicy]

    def get(self, request):
        черновик = services.current_draft()
        if черновик is None:
            # Пустой ответ, а не `404`: «черновика ещё нет» — это обычное
            # начало работы, а не ошибка. Мастер на `404` показал бы страницу
            # ошибки вместо первого шага.
            return Response({"draft": None})
        return Response(_черновик(черновик))

    def put(self, request):
        документ = request.data.get("payload")
        if not isinstance(документ, dict):
            raise ValidationError({"payload": "Ожидался объект JSON с документом"})

        правка = _номер_правки(request)
        try:
            черновик = services.save_draft(
                документ, user=request.user, expected_revision=правка
            )
        except services.DraftConflict as отказ:
            # Чужая правка. Затереть её значило бы потерять работу человека,
            # который сейчас сидит в соседней вкладке.
            raise DomainError(str(отказ)) from отказ
        return Response(_черновик(черновик))


class ProfileValidateView(APIView):
    """Сухая проверка черновика: нарушения без записи.

    Отдельный маршрут, а не ответ публикации, потому что спрашивают их в разное
    время: нарушения нужны по ходу работы, а публикация — один раз в конце.
    """

    permission_classes = [ByPolicy]

    def post(self, request):
        документ = request.data.get("payload")
        if документ is None:
            черновик = services.current_draft()
            if черновик is None:
                raise DomainError("У организации нет черновика профиля")
            документ = черновик.payload
        if not isinstance(документ, dict):
            raise ValidationError({"payload": "Ожидался объект JSON с документом"})

        нарушения = check_publishable(документ, services.default_catalog())
        return Response(
            {
                "publishable": not нарушения,
                "violations": [_нарушение(н) for н in нарушения],
            }
        )


class ProfilePreviewView(APIView):
    """Предпросмотр: что получится, если опубликовать (R3-60-05).

    Ничего не пишет. Проверка, оставляющая следы, перестаёт быть проверкой — её
    начинают бояться, а пугливый администратор настройку не проверяет вовсе.
    """

    permission_classes = [ByPolicy]

    def post(self, request):
        документ = request.data.get("payload")
        if документ is None:
            черновик = services.current_draft()
            if черновик is None:
                raise DomainError("У организации нет черновика профиля")
            документ = черновик.payload
        if not isinstance(документ, dict):
            raise ValidationError({"payload": "Ожидался объект JSON с документом"})

        адаптер = документ.get("adapter") or {}
        каталог = services.default_catalog()
        возможности = каталог.capabilities(
            str(адаптер.get("name") or ""),
            str(адаптер.get("version") or ""),
        )
        нарушения = check_publishable(документ, каталог)
        return Response(
            {
                "preview": build_preview(документ, capabilities=возможности).as_dict(),
                "publishable": not нарушения,
                "violations": [_нарушение(н) for н in нарушения],
            }
        )


class ProfilePublishView(APIView):
    """Публикация черновика новой версией (К-2 п. 2)."""

    permission_classes = [ByPolicy]

    def post(self, request):
        черновик = services.current_draft()
        if черновик is None:
            raise DomainError("У организации нет черновика профиля: публиковать нечего")

        примечание = str(request.data.get("note") or "")
        try:
            версия = services.publish(
                черновик.payload,
                catalog=services.default_catalog(),
                user=request.user,
                note=примечание,
            )
        except services.NotPublishable as отказ:
            # Причины публикации — не общая ошибка валидации, а список мест,
            # каждое со ссылкой на поле: мастер подсвечивает их и переводит
            # фокус (критерий 60.2). Поэтому код отдельный, а не `E_VALIDATION`.
            raise ProfileNotPublishable(отказ.violations) from отказ
        return Response(_версия(версия), status=status.HTTP_201_CREATED)


class ProfileVersionListView(APIView):
    """История версий профиля (экран S11)."""

    permission_classes = [ByPolicy]

    def get(self, request):
        from axon.profiles.models import ProfileVersion

        версии = ProfileVersion.objects.order_by("-number")[:ПРЕДЕЛ_ИСТОРИИ]
        return Response({"items": [_версия(в) for в in версии]})


class ProfileRollbackView(APIView):
    """Откат к прежней версии: публикация новой с её содержанием (К-2 п. 3)."""

    permission_classes = [ByPolicy]

    def post(self, request):
        номер = request.data.get("number")
        try:
            номер = int(номер)
        except (TypeError, ValueError) as отказ:
            raise ValidationError({"number": "Ожидается номер версии, целое"}) from отказ

        try:
            версия = services.rollback_to(
                номер, catalog=services.default_catalog(), user=request.user
            )
        except services.VersionNotFound as отказ:
            raise NotFound(str(отказ)) from отказ
        except services.NotPublishable as отказ:
            # Версия могла стать непубликуемой: адаптер исчез, и работать по ней
            # больше нельзя. Это отказ с причиной, а не тихая порча.
            raise ProfileNotPublishable(отказ.violations) from отказ
        return Response(_версия(версия), status=status.HTTP_201_CREATED)


class ProfileSandboxView(APIView):
    """Песочница: снимок черновика для тестового чата (К-2 п. 6, ADR-0025).

    Возвращает ссылку на снимок и ключ виджета организации. Разговор дальше
    идёт обычным чатом, но по снимку: отдельного чата для песочницы нет
    нарочно — проверять надо тот же путь, по которому пойдут клиенты.
    """

    permission_classes = [ByPolicy]

    def post(self, request):
        try:
            снимок = services.snapshot_draft(user=request.user)
        except services.SandboxUnavailable as отказ:
            raise DomainError(str(отказ)) from отказ
        return Response(
            {
                "snapshot_id": str(снимок.id),
                "draft_revision": снимок.draft_revision,
                "expires_at": снимок.expires_at.isoformat(timespec="seconds"),
            },
            status=status.HTTP_201_CREATED,
        )


# ─────────────────────────── представление данных ───────────────────────────


#: Сколько версий отдаётся в истории. Больше на экран всё равно не помещается, а
#: вся история организации может быть длинной.
ПРЕДЕЛ_ИСТОРИИ = 50


def _черновик(черновик) -> dict:
    return {
        "draft": {
            "id": str(черновик.id),
            "revision": черновик.revision,
            "payload": черновик.payload,
            "updated_at": черновик.updated_at.isoformat(timespec="seconds"),
        }
    }


def _версия(версия) -> dict:
    return {
        "id": str(версия.id),
        "number": версия.number,
        "status": версия.status,
        "checksum": версия.checksum,
        "note": версия.note,
        "created_at": версия.created_at.isoformat(timespec="seconds"),
    }


def _нарушение(нарушение) -> dict:
    """Нарушение в виде, пригодном для подсветки поля в мастере.

    Путь отдаётся как есть: по нему интерфейс находит контрол и переводит на
    него фокус (критерий 60.2). Склей мы путь с текстом — мастер показал бы
    сообщение, но не нашёл бы, что подсветить.
    """
    return {
        "code": нарушение.code,
        "path": нарушение.path,
        "message": нарушение.message,
        "class": нарушение.klass,
    }
