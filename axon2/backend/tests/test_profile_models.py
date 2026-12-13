"""Модели профиля: неизменяемость версии и канонизация (К-2, задача R3-30-01).

Неизменяемость версии профиля проверяется на **трёх уровнях**, и это не
избыточность: каждая преграда закрывает свой путь, а вместе они закрывают все.

| Преграда | Что ловит | Чем обходится в одиночку |
|---|---|---|
| отказ в модели | обычный код приложения | запросом мимо ORM |
| триггер базы | прямой SQL, ошибку в миграции | правами владельца таблицы |
| права роли приложения | `TRUNCATE`, который триггер не видит | сменой роли подключения |

Поэтому здесь есть и проверка через ORM, и проверка прямым SQL: вторая доказывает,
что первая не единственная.
"""

from __future__ import annotations

import uuid
from decimal import Decimal

import pytest
from django.db import DatabaseError, connection, transaction
from django.utils import timezone

from axon.core.profile.canonical import NotCanonicalizable, canonical_json, checksum
from axon.core.tenancy import organization_scope
from axon.profiles.models import AdapterBinding, ProfileDraft, ProfileVersion
from tests.test_profile_schema import минимальный

pytestmark = pytest.mark.django_db


def версия(tenant, номер: int = 1, **поля) -> ProfileVersion:
    payload = поля.pop("payload", минимальный())
    return ProfileVersion.objects.create(
        number=номер,
        schema_version="1.0",
        payload=payload,
        checksum=checksum(payload),
        published_at=timezone.now(),
        **поля,
    )


# ─────────────────────────── канонизация ───────────────────────────


def test_порядок_ключей_не_влияет_на_контрольную_сумму():
    """Порядок ключей в JSON смысла не несёт, а в тексте различается."""
    assert checksum({"b": 1, "a": 2}) == checksum({"a": 2, "b": 1})


def test_порядок_элементов_списка_влияет():
    """Список — это порядок: этапы сценария и варианты перечисления упорядочены."""
    assert checksum({"x": [1, 2]}) != checksum({"x": [2, 1]})


def test_запись_числа_не_влияет_на_сумму():
    """`1.50` и `1.5` — одно число. Запись не должна менять сумму."""
    assert checksum({"x": Decimal("1.50")}) == checksum({"x": Decimal("1.5")})
    assert checksum({"x": Decimal("100")}) == checksum({"x": 100})


def test_русский_текст_не_экранируется():
    assert canonical_json({"имя": "Гостиница"}) == '{"имя":"Гостиница"}'


def test_плавающая_точка_отвергается():
    """Двоичная плавающая точка не хранит 0.1 точно, и сумма перестала бы быть
    признаком равенства документов."""
    with pytest.raises(NotCanonicalizable):
        canonical_json({"x": 0.1})


def test_сумма_считается_независимо_от_реализации():
    """Контроль: сумму можно пересчитать сторонними средствами.

    Если бы её нельзя было воспроизвести, она не годилась бы как признак
    правильности отката (К-2 п. 3).
    """
    import hashlib

    документ = {"b": "я", "a": 1}
    ожидается = hashlib.sha256('{"a":1,"b":"я"}'.encode("utf-8")).hexdigest()
    assert checksum(документ) == ожидается
    assert len(checksum(документ)) == 64


# ─────────────────────── неизменяемость через ORM ───────────────────────


def test_версия_не_меняет_содержание_через_orm(пустые_организации):
    with organization_scope(пустые_организации.a.org.id):
        в = версия(пустые_организации.a)
        в.payload = {"подделка": True}
        with pytest.raises(NotImplementedError):
            в.save(update_fields=["payload"])
        with pytest.raises(NotImplementedError):
            в.save()


def test_версия_не_удаляется_через_orm(пустые_организации):
    with organization_scope(пустые_организации.a.org.id):
        в = версия(пустые_организации.a)
        with pytest.raises(NotImplementedError):
            в.delete()


def test_статус_версии_менять_можно(пустые_организации):
    """Публикация новой версии переводит прежнюю в архив — это штатный путь."""
    with organization_scope(пустые_организации.a.org.id):
        в = версия(пустые_организации.a)
        в.status = ProfileVersion.Status.ARCHIVED
        в.save(update_fields=["status"])
        assert ProfileVersion.objects.get(pk=в.pk).status == "archived"


# ─────────────────── неизменяемость на уровне базы ───────────────────


@pytest.mark.parametrize("поле", ["payload", "checksum", "number", "schema_version"])
def test_прямой_sql_не_меняет_содержание_версии(пустые_организации, поле):
    """Критерий R3-30-01: четыре поля защищены базой, а не только кодом."""
    значения = {
        "payload": "'{\"x\":1}'::jsonb",
        "checksum": "'" + "0" * 64 + "'",
        "number": "999",
        "schema_version": "'9.9'",
    }
    with organization_scope(пустые_организации.a.org.id):
        в = версия(пустые_организации.a)
        with connection.cursor() as cur:
            точка = transaction.savepoint()
            try:
                with pytest.raises(DatabaseError) as ошибка:
                    cur.execute(
                        f"UPDATE profile_versions SET {поле} = {значения[поле]} WHERE id = %s",
                        [str(в.pk)],
                    )
            finally:
                transaction.savepoint_rollback(точка)
        assert "неизменяемо" in str(ошибка.value), str(ошибка.value)


def test_прямой_sql_не_удаляет_версию(пустые_организации):
    with organization_scope(пустые_организации.a.org.id):
        в = версия(пустые_организации.a)
        with connection.cursor() as cur:
            точка = transaction.savepoint()
            try:
                with pytest.raises(DatabaseError) as ошибка:
                    cur.execute("DELETE FROM profile_versions WHERE id = %s", [str(в.pk)])
            finally:
                transaction.savepoint_rollback(точка)
        assert "не удаляется" in str(ошибка.value), str(ошибка.value)


def test_смена_статуса_прямым_sql_разрешена(пустые_организации):
    """Контроль: триггер запрещает не всякое изменение, а изменение содержания.

    Без этой проверки триггер, запрещающий вообще всё, выглядел бы работающим.
    """
    with organization_scope(пустые_организации.a.org.id):
        в = версия(пустые_организации.a)
        with connection.cursor() as cur:
            cur.execute(
                "UPDATE profile_versions SET status = 'archived' WHERE id = %s",
                [str(в.pk)],
            )
        assert ProfileVersion.objects.get(pk=в.pk).status == "archived"


# ─────────────────────────── изоляция ───────────────────────────


def test_версии_профиля_изолированы_по_организациям(пустые_организации):
    with organization_scope(пустые_организации.a.org.id):
        версия(пустые_организации.a, номер=1)
    with organization_scope(пустые_организации.b.org.id):
        версия(пустые_организации.b, номер=1)
        assert ProfileVersion.objects.count() == 1
    with organization_scope(пустые_организации.a.org.id):
        assert ProfileVersion.objects.count() == 1


def test_номер_версии_уникален_в_организации(пустые_организации):
    from django.db.utils import IntegrityError

    with organization_scope(пустые_организации.a.org.id):
        версия(пустые_организации.a, номер=1)
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                версия(пустые_организации.a, номер=1)


def test_черновик_хранит_невалидный_документ(пустые_организации):
    """ТЗ 3.1.3: мастер идёт по шагам, и требовать полноты на третьем из шести
    значит не дать сохраниться."""
    with organization_scope(пустые_организации.a.org.id):
        черновик = ProfileDraft.objects.create(payload={"meta": {"name": "Пока только имя"}})
        assert ProfileDraft.objects.get(pk=черновик.pk).revision == 1


def test_дробные_числа_читаются_из_базы_как_decimal(пустые_организации):
    """Иначе контрольная сумма перестала бы быть признаком равенства."""
    with organization_scope(пустые_организации.a.org.id):
        черновик = ProfileDraft.objects.create(payload={"цена": 1.5})
        прочитано = ProfileDraft.objects.get(pk=черновик.pk).payload
        assert isinstance(прочитано["цена"], Decimal), type(прочитано["цена"])
        assert checksum(прочитано) == checksum({"цена": Decimal("1.5")})


def test_привязка_адаптера_не_хранит_секрет(пустые_организации):
    """АИ-2, К-1.3: в базе ссылка, а не значение."""
    with organization_scope(пустые_организации.a.org.id):
        привязка = AdapterBinding.objects.create(
            adapter_name="hotel",
            adapter_version="1.0",
            config_ref="secret://adapter/hotel/42",
        )
        assert привязка.config_ref.startswith("secret://")
        assert AdapterBinding.objects.filter(adapter_name="hotel").count() == 1


def test_дубль_привязки_адаптера_отвергается(пустые_организации):
    from django.db.utils import IntegrityError

    with organization_scope(пустые_организации.a.org.id):
        AdapterBinding.objects.create(adapter_name="hotel", adapter_version="1.0")
        with pytest.raises(IntegrityError):
            with transaction.atomic():
                AdapterBinding.objects.create(adapter_name="hotel", adapter_version="1.0")


def test_несуществующий_идентификатор_версии_не_находится(пустые_организации):
    with organization_scope(пустые_организации.a.org.id):
        assert not ProfileVersion.objects.filter(pk=uuid.uuid4()).exists()
