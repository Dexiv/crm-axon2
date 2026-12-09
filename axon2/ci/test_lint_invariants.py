"""Самопроверка линтера инвариантов (lint_invariants.py).

Зачем: линтер, который молча перестал находить нарушения, неотличим от чистого кода.
Здесь на искусственных фрагментах проверяется обе стороны: нарушение ДОЛЖНО быть
поймано (на конкретной строке), корректный код ловиться НЕ должен.

Это отдельный этап сборки (R7): он идёт раньше основного прогона линтера. Красный
результат этапа означает, что сломан сам линтер, и его вывод на коде проекта не
заслуживает доверия.

Запуск (без pytest, только стандартная библиотека):
    python ci/test_lint_invariants.py
    python -m pytest ci/test_lint_invariants.py     (то же самое, если pytest установлен)
"""

from __future__ import annotations

import configparser
import contextlib
import io
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from textwrap import dedent

sys.path.insert(0, str(Path(__file__).resolve().parent))

import lint_invariants as li  # noqa: E402

AI1, AI3, AI4, AI8, AI10 = li.AI1, li.AI3, li.AI4, li.AI8, li.AI10


def src(text: str) -> str:
    """Фрагмент без ведущего перевода строки: первая строка кода имеет номер 1."""
    return dedent(text).lstrip("\n")


def found(source: str, relpath: str) -> set[tuple[str, int]]:
    return {(v.rule, v.line) for v in li.lint_source(src(source), relpath)}


# --------------------------------------------------------------------------------------
# Фикстуры «должно быть поймано»: (название, путь от axon, код, ожидаемое {(инвариант, строка)})
# --------------------------------------------------------------------------------------

MUST_CATCH: list[tuple[str, str, str, set[tuple[str, int]]]] = [
    # АИ-1 ------------------------------------------------------------------------------
    ("АИ-1: переменная", "core/dialog/a.py", "hotel_id = 1\n", {(AI1, 1)}),
    ("АИ-1: класс в CamelCase", "core/dialog/a.py", "class HotelRoom:\n    pass\n", {(AI1, 1)}),
    ("АИ-1: аргумент функции", "core/request/a.py", "def f(guest):\n    return guest\n", {(AI1, 1), (AI1, 2)}),
    ("АИ-1: имя функции", "core/request/a.py", "def sport_tariff():\n    pass\n", {(AI1, 1)}),
    ("АИ-1: условие по профилю", "core/dialog/a.py", 'if profile == "hotel":\n    pass\n', {(AI1, 1)}),
    ("АИ-1: ключ-однословник", "core/dialog/a.py", 'KEY = "training"\n', {(AI1, 1)}),
    ("АИ-1: комментарий латиницей", "core/dialog/a.py", "x = 1  # the booking flow\n", {(AI1, 1)}),
    ("АИ-1: комментарий кириллицей", "core/dialog/a.py", "x = 1  # занятие по плаванию\n", {(AI1, 1)}),
    ("АИ-1: форма «гостя»", "core/dialog/a.py", "# письмо гостя\nx = 1\n", {(AI1, 1)}),
    ("АИ-1: докстринг, строка внутри", "core/dialog/a.py", '"""Модуль.\n\nПродажа абонемента.\n"""\n', {(AI1, 3)}),
    ("АИ-1: идентификатор кириллицей", "core/dialog/a.py", "бронь = 1\n", {(AI1, 1)}),
    ("АИ-1: «номер» как имя", "core/dialog/a.py", "номер = 1\n", {(AI1, 1)}),
    ("АИ-1: «номер» как строка-ключ", "core/dialog/a.py", 'KEY = "номер"\n', {(AI1, 1)}),
    ("АИ-1: имя модуля", "core/dialog/hotel_utils.py", "x = 1\n", {(AI1, 1)}),
    ("АИ-1: booking вне create_booking в ports", "core/ports/a.py", "def cancel_booking(self): ...\n", {(AI1, 1)}),
    ("АИ-1: booking_id в ports", "core/ports/a.py", "booking_id = 1\n", {(AI1, 1)}),
    ("АИ-1: create_booking вне ports", "core/dialog/a.py", "def create_booking(self): ...\n", {(AI1, 1)}),
    ("АИ-1: create_booking в ports, но с чужим словом", "core/ports/a.py", "# create_booking для hotel\n", {(AI1, 1)}),
    ("АИ-1: исключение для другого инварианта не помогает", "core/dialog/a.py",
     "x = 1  # инвариант АИ-8: разрешено, причина достаточно длинная hotel\n", {(AI1, 1)}),
    # АИ-3 ------------------------------------------------------------------------------
    ("АИ-3: from providers", "api/views.py", "from axon.providers.llm import Client\n", {(AI3, 1)}),
    ("АИ-3: from adapters", "api/views.py", "from axon.adapters import hotel\n", {(AI3, 1)}),
    ("АИ-3: import providers as", "api/views.py", "import axon.providers as p\n", {(AI3, 1)}),
    ("АИ-3: относительный импорт", "api/views.py", "from .. import adapters\n", {(AI3, 1)}),
    ("АИ-3: from axon import providers", "api/views.py", "from axon import providers\n", {(AI3, 1)}),
    ("АИ-3: ленивый импорт в функции", "api/views.py",
     "def h():\n    from axon.providers.llm import Client\n    return Client\n", {(AI3, 2)}),
    ("АИ-3: динамический импорт", "api/v1/views.py",
     'import importlib\nimportlib.import_module("axon.adapters.hotel")\n', {(AI3, 2)}),
    # АИ-4 ------------------------------------------------------------------------------
    ("АИ-4: eval", "core/profile/i.py", 'eval("1+1")\n', {(AI4, 1)}),
    ("АИ-4: exec", "core/profile/i.py", "exec(code)\n", {(AI4, 1)}),
    ("АИ-4: compile", "core/profile/i.py", 'compile(s, "f", "exec")\n', {(AI4, 1)}),
    ("АИ-4: псевдоним eval", "core/profile/i.py", "run = eval\n", {(AI4, 1)}),
    ("АИ-4: builtins.exec", "core/profile/i.py", "import builtins\nbuiltins.exec(c)\n", {(AI4, 2)}),
    ("АИ-4: import os", "core/profile/i.py", "import os\n", {(AI4, 1)}),
    ("АИ-4: from os import path", "core/profile/i.py", "from os import path\n", {(AI4, 1)}),
    ("АИ-4: subprocess", "core/profile/i.py", "import subprocess\n", {(AI4, 1)}),
    ("АИ-4: pathlib", "core/profile/i.py", "from pathlib import Path\n", {(AI4, 1)}),
    ("АИ-4: socket", "core/profile/i.py", "import socket\n", {(AI4, 1)}),
    ("АИ-4: requests", "core/profile/sub/i.py", "import requests\n", {(AI4, 1)}),
    ("АИ-4: django.db.models", "core/profile/i.py", "import django.db.models\n", {(AI4, 1)}),
    ("АИ-4: from django import db", "core/profile/i.py", "from django import db\n", {(AI4, 1)}),
    ("АИ-4: __import__", "core/profile/i.py", '__import__("socket")\n', {(AI4, 1)}),
    # АИ-8 ------------------------------------------------------------------------------
    ("АИ-8: dataclass, float", "core/request/d.py",
     "from dataclasses import dataclass\n\n@dataclass\nclass P:\n    total_price: float\n", {(AI8, 5)}),
    ("АИ-8: float | None", "core/request/d.py", "class P:\n    amount: float | None = None\n", {(AI8, 2)}),
    ("АИ-8: Optional[float]", "core/request/d.py", "class P:\n    tariff: Optional[float]\n", {(AI8, 2)}),
    ("АИ-8: строковая аннотация", "core/request/d.py", 'class P:\n    cost: "float"\n', {(AI8, 2)}),
    ("АИ-8: подитог", "core/request/d.py", "class P:\n    subtotal: float\n", {(AI8, 2)}),
    ("АИ-8: FloatField модели", "core/request/m.py", "class M(models.Model):\n    price = models.FloatField()\n", {(AI8, 2)}),
    ("АИ-8: FloatField сериализатора", "api/s.py", "class S:\n    total = serializers.FloatField()\n", {(AI8, 2)}),
    ("АИ-8: миграция AddField", "core/request/migrations/0002.py",
     'migrations.AddField(model_name="r", name="amount", field=models.FloatField())\n', {(AI8, 1)}),
    ("АИ-8: миграция CreateModel", "core/request/migrations/0001.py",
     'fields = [("id", models.AutoField()), ("price", models.FloatField())]\n', {(AI8, 1)}),
    # АИ-10 -----------------------------------------------------------------------------
    ("АИ-10: request.data[...]", "api/v.py", 'org = request.data["org_id"]\n', {(AI10, 1)}),
    ("АИ-10: request.data.get", "api/v.py", 'org = request.data.get("organization_id")\n', {(AI10, 1)}),
    ("АИ-10: request.GET.get", "workers/t.py", 'org = request.GET.get("org_id")\n', {(AI10, 1)}),
    ("АИ-10: request.POST", "api/v.py", 'org = request.POST["org_id"]\n', {(AI10, 1)}),
    ("АИ-10: self.request.query_params", "api/v.py", 'org = self.request.query_params["organization_id"]\n', {(AI10, 1)}),
    ("АИ-10: kwargs[...]", "core/request/s.py", 'org = kwargs["org_id"]\n', {(AI10, 1)}),
    ("АИ-10: self.kwargs.get", "api/v.py", 'org = self.kwargs.get("organization_id")\n', {(AI10, 1)}),
    ("АИ-10: параметр обработчика", "api/v.py", "def get(self, request, org_id):\n    return 1\n", {(AI10, 1)}),
    ("АИ-10: all_objects у модели", "api/v.py", "rows = Request.all_objects.filter(x=1)\n", {(AI10, 1)}),
    ("АИ-10: all_objects в воркере", "workers/t.py", "rows = M.all_objects.all()\n", {(AI10, 1)}),
    ("АИ-10: all_objects в ядре", "core/events/m.py", "rows = EventLog.all_objects.all()\n", {(AI10, 1)}),
    # Сами исключения и разбор -----------------------------------------------------------
    ("исключение без причины", "core/dialog/a.py", "x = 1  # инвариант: разрешено\n", {(li.RULE_EXCEPTION, 1)}),
    ("исключение с короткой причиной", "core/dialog/a.py", "x = 1  # инвариант: разрешено, ок\n", {(li.RULE_EXCEPTION, 1)}),
    ("исключение с опечаткой", "core/dialog/a.py", "x = 1  # инвариант: разрешенно, причина причина\n", {(li.RULE_EXCEPTION, 1)}),
    ("исключение не действует на вторую строку ниже", "api/v.py",
     "# инвариант: разрешено, причина подробная\nx = 1\norg = request.data['org_id']\n", {(AI10, 3)}),
    ("трейлинг-исключение не действует на следующую строку", "api/v.py",
     "a = 1  # инвариант: разрешено, причина подробная\norg = request.data['org_id']\n", {(AI10, 2)}),
    ("файл с синтаксической ошибкой", "core/dialog/a.py", "def (:\n", {(li.RULE_PARSE, 1)}),
]

# --------------------------------------------------------------------------------------
# Фикстуры «не должно быть поймано»: (название, путь, код)
# --------------------------------------------------------------------------------------

MUST_PASS: list[tuple[str, str, str]] = [
    # АИ-1
    ("АИ-1: слово внутри другого (transport)", "core/dialog/a.py", "transport = 1\npassport = 2\nmushroom = 3\n"),
    ("АИ-1: нейтральный код", "core/dialog/a.py", "def apply(event):\n    return event\n"),
    ("АИ-1: «номер» в комментарии", "core/events/a.py", "# Номер события в рамках агрегата\nx = 1\n"),
    ("АИ-1: «номер» в докстринге", "core/events/a.py", '"""Номер версии присваивает журнал."""\n'),
    ("АИ-1: «номер» в сообщении", "core/events/a.py", 'MSG = "Неверный номер версии события"\n'),
    ("АИ-1: create_booking в ports (def)", "core/ports/a.py", "class Port:\n    def create_booking(self, quote): ...\n"),
    ("АИ-1: create_booking в ports (вызов и текст)", "core/ports/a.py",
     'x = port.create_booking\n# метод create_booking создаёт операцию\n"""Метод create_booking."""\n'),
    ("АИ-1: вне ядра лексемы разрешены", "adapters/hotel/a.py", "class HotelRoom:\n    booking = 1  # гость\n"),
    ("АИ-1: исключение на той же строке", "core/dialog/a.py",
     "x = 1  # инвариант: разрешено, пример из справки по профилю hotel\n"),
    ("АИ-1: исключение строкой выше", "core/dialog/a.py",
     "# инвариант: разрешено, это тестовая строка, а не логика ядра\nx = 'hotel'\n"),
    ("АИ-1: исключение с перечнем (латиница в номере)", "core/dialog/a.py",
     "# инвариант AI-1: разрешено, пример из документации\nx = 'hotel'\n"),
    ("АИ-1: исключение на докстринг", "core/dialog/a.py",
     '# инвариант: разрешено, цитата из ТЗ заказчика\n"""Текст.\n\nПро hotel.\n"""\n'),
    # АИ-3
    ("АИ-3: api импортирует ядро и проекции", "api/v.py",
     "from axon.core.ports import Port\nfrom axon.projections import view\nfrom .serializers import S\n"),
    ("АИ-3: похожее имя", "api/v.py", "import axon.providers_docs\nimport axon.adapters_note\n"),
    ("АИ-3: workers вправе", "workers/t.py", "from axon.providers.llm import Client\nfrom axon.adapters import hotel\n"),
    ("АИ-3: относительный импорт внутри api", "api/v1/v.py", "from .. import serializers\nfrom ..adapters_x import y\n"),
    ("АИ-3: исключение (линтер уважает, import-linter нет)", "api/v.py",
     "from axon.providers import x  # инвариант: разрешено, только для проверки линтера\n"),
    # АИ-4
    ("АИ-4: re.compile законен", "core/profile/i.py", 'import re\nPATTERN = re.compile("a+")\n'),
    ("АИ-4: безопасные импорты", "core/profile/i.py", "import json\nfrom dataclasses import dataclass\nfrom axon.core.events import x\n"),
    ("АИ-4: похожие имена", "core/profile/i.py", "def evaluate(node): ...\nexecutor = 1\nos_name = 2\n"),
    ("АИ-4: вне core/profile eval допустим для этого линтера", "core/verification/v.py", "import os\n"),
    ("АИ-4: infra может os", "infra/s.py", "import os\nimport subprocess\n"),
    # АИ-8
    ("АИ-8: целое и Decimal", "core/request/d.py",
     "class P:\n    amount_minor: int\n    price: Decimal\n    total: Decimal | None = None\n"),
    ("АИ-8: float не для денег", "core/request/d.py",
     "class P:\n    confidence: float\n    summary: float\n    checksum: float\n    ratio = models.FloatField()\n"),
    ("АИ-8: float в параметре и локальной переменной", "core/request/d.py",
     "def f(amount: float) -> float:\n    total: float = 0.0\n    return total\n"),
    ("АИ-8: исключение", "core/request/d.py",
     "class P:\n    # инвариант АИ-8: разрешено, это тестовая сумма измеренная секундомером\n    total_time: float\n"),
    ("АИ-8: миграция с корректным полем", "core/request/migrations/0001.py",
     'fields = [("price_minor", models.BigIntegerField()), ("score", models.FloatField())]\n'),
    # АИ-10
    ("АИ-10: другие ключи запроса", "api/v.py", 'name = request.data["name"]\nq = request.GET.get("page")\n'),
    ("АИ-10: организация из пользователя и сессии", "api/v.py",
     'org = request.user.organization_id\nsession_org = request.session["org_id"]\n'),
    ("АИ-10: infra читает всё", "infra/m.py", 'org = request.data["org_id"]\nrows = M.all_objects.all()\n'),
    ("АИ-10: all_objects в миграции", "core/request/migrations/0001.py", "rows = M.all_objects.all()\n"),
    ("АИ-10: объявление менеджера в модели", "core/request/m.py", "class M:\n    all_objects = Manager()\n"),
    ("АИ-10: обработчик без org_id", "api/v.py", "def get(self, request, pk):\n    return pk\n"),
    ("АИ-10: сервис с явным параметром организации", "core/events/s.py",
     "def append(*, organization_id, events):\n    return organization_id\n"),
    ("АИ-10: исключение", "core/events/s.py",
     "# инвариант: разрешено, перестроение проекций идёт в system_scope\nrows = E.all_objects.all()\n"),
    ("АИ-10: исключение на нескольких инвариантах", "core/events/s.py",
     "# инвариант АИ-10, АИ-1: разрешено, перестроение проекций идёт в system_scope\nrows = E.all_objects.all()\n"),
]


class MustCatch(unittest.TestCase):
    def test_every_bad_fragment_is_caught(self) -> None:
        for name, relpath, code, expected in MUST_CATCH:
            with self.subTest(name):
                self.assertEqual(found(code, relpath), expected)


class MustPass(unittest.TestCase):
    def test_no_false_positives(self) -> None:
        for name, relpath, code in MUST_PASS:
            with self.subTest(name):
                self.assertEqual(li.lint_source(src(code), relpath), [])


class LinterIsAlive(unittest.TestCase):
    """Защита от молчаливой поломки самих проверок."""

    def test_all_five_invariants_are_registered(self) -> None:
        self.assertEqual({rule for rule, _ in li.CHECKS}, {AI1, AI3, AI4, AI8, AI10})

    def test_every_check_function_fires_on_some_bad_fragment(self) -> None:
        for rule, check in li.CHECKS:
            with self.subTest(check.__name__):
                fired = False
                for _, relpath, code, expected in MUST_CATCH:
                    if not any(r == rule for r, _ in expected):
                        continue
                    ctx = li.build_context(src(code), relpath)
                    if list(check(ctx)):
                        fired = True
                        break
                self.assertTrue(fired, f"{check.__name__} не сработала ни на одном плохом примере")

    def test_each_invariant_has_enough_bad_examples(self) -> None:
        for rule in (AI1, AI3, AI4, AI8, AI10):
            count = sum(1 for _, _, _, exp in MUST_CATCH if any(r == rule for r, _ in exp))
            self.assertGreaterEqual(count, 5, f"мало плохих примеров для {rule}")


class CommandLine(unittest.TestCase):
    def _project(self, files: dict[str, str]) -> Path:
        root = Path(tempfile.mkdtemp(prefix="axon-lint-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        for rel, text in files.items():
            target = root / li.PACKAGE_DIR / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text, encoding="utf-8")
        return root

    def _run_main(self, root: Path) -> tuple[int, str]:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            code = li.main([str(root)])
        return code, buffer.getvalue()

    def test_dirty_project_returns_1_with_file_and_line(self) -> None:
        root = self._project({"core/dialog/a.py": "x = 1\nhotel = 2\n"})
        code, out = self._run_main(root)
        self.assertEqual(code, 1)
        self.assertIn("core/dialog/a.py:2:", out)
        self.assertIn("[АИ-1]", out)

    def test_clean_project_returns_0(self) -> None:
        root = self._project({"core/dialog/a.py": "x = 1\n", "api/v.py": "y = 2\n"})
        code, out = self._run_main(root)
        self.assertEqual(code, 0)
        self.assertIn("нарушений нет", out)

    def test_nested_directories_are_scanned(self) -> None:
        root = self._project({"core/profile/deep/er/i.py": "import os\n"})
        self.assertEqual(self._run_main(root)[0], 1)

    def test_unparsable_file_fails_build(self) -> None:
        root = self._project({"core/dialog/a.py": "def (:\n"})
        self.assertEqual(self._run_main(root)[0], 1)

    def test_missing_package_returns_2(self) -> None:
        root = Path(tempfile.mkdtemp(prefix="axon-lint-empty-"))
        self.addCleanup(lambda: __import__("shutil").rmtree(root, ignore_errors=True))
        err = io.StringIO()
        with contextlib.redirect_stderr(err), contextlib.redirect_stdout(io.StringIO()):
            code = li.main([str(root)])
        self.assertEqual(code, 2)

    def test_real_process_exit_code(self) -> None:
        """Настоящий запуск скрипта: код возврата и вывод через трубу (кодировка Windows)."""
        root = self._project({"core/dialog/a.py": "room = 1\n"})
        script = Path(li.__file__).resolve()
        result = subprocess.run(
            [sys.executable, "-I", str(script), str(root)], capture_output=True, check=False
        )
        self.assertEqual(result.returncode, 1)
        self.assertIn("[АИ-1]", result.stdout.decode("utf-8"))


class ImportLinterConfig(unittest.TestCase):
    """Конфигурация import-linter не должна тихо потерять контракты."""

    CONFIG = Path(__file__).resolve().parent.parent / ".importlinter"

    def _contracts(self) -> dict[str, dict[str, str]]:
        parser = configparser.ConfigParser(interpolation=None)
        parser.read(self.CONFIG, encoding="utf-8")
        prefix = "importlinter:contract:"
        return {s[len(prefix):]: dict(parser[s]) for s in parser.sections() if s.startswith(prefix)}

    def test_contract_set(self) -> None:
        contracts = self._contracts()
        self.assertGreaterEqual(len(contracts), 9)
        names = " | ".join(c["name"] for c in contracts.values())
        for required in ("АИ-1", "АИ-3", "core.verification", "core.profile", "слои"):
            self.assertIn(required, names)
        self.assertTrue(any(c["type"] == "layers" for c in contracts.values()))

    def test_ai3_contract_forbids_both_packages(self) -> None:
        contract = next(c for c in self._contracts().values() if c["name"].startswith("АИ-3"))
        self.assertIn("axon.providers", contract["forbidden_modules"])
        self.assertIn("axon.adapters", contract["forbidden_modules"])
        self.assertIn("axon.api", contract["source_modules"])

    def test_no_ignore_imports(self) -> None:
        active = [
            line for line in self.CONFIG.read_text(encoding="utf-8").splitlines()
            if line.strip().startswith("ignore_imports")
        ]
        self.assertEqual(active, [], "исключения в import-linter запрещены (решение уровня ADR)")


if __name__ == "__main__":
    unittest.main(verbosity=2)
