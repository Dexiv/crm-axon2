#!/usr/bin/env python3
"""Линтер архитектурных инвариантов AXON-2.

Проверяет инварианты, которые import-linter выразить не может (АИ-1, АИ-4, АИ-8, АИ-10),
и дублирует АИ-3 на уровне исходников (второй рубеж после .importlinter).
Источник правил: вкр/ТЗ/00_КОНТРАКТЫ.md, раздел 1; ADR-0005, ADR-0022.

Принципы:
  * разбор через ast и tokenize, регулярные выражения только для слов внутри текста;
  * только стандартная библиотека, Python 3.12+, пути через pathlib;
  * файл, который не удалось разобрать, считается нарушением (иначе ошибка синтаксиса
    молча выключила бы проверку);
  * уровня «предупреждение» нет: любое нарушение даёт код возврата 1.

Использование:
    python ci/lint_invariants.py <корень проекта axon2>

Коды возврата: 0 нарушений нет, 1 есть нарушения, 2 ошибка запуска (нет каталога).

Осознанное исключение помечается комментарием на той же строке или на строке выше:
    # инвариант: разрешено, <причина не короче 10 символов>
    # инвариант АИ-8: разрешено, <причина>      (только для перечисленных инвариантов)
Исключение без причины или с опечаткой в формате само является нарушением.
"""

from __future__ import annotations

import ast
import io
import re
import sys
import tokenize
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

# --------------------------------------------------------------------------------------
# Константы правил
# --------------------------------------------------------------------------------------

# Корень пакета относительно корня проекта.
PACKAGE_DIR = Path("backend") / "axon"
PACKAGE_NAME = "axon"

# Идентификаторы нарушений.
AI1, AI3, AI4, AI8, AI10 = "АИ-1", "АИ-3", "АИ-4", "АИ-8", "АИ-10"
RULE_PARSE = "РАЗБОР"
RULE_EXCEPTION = "ИСКЛЮЧЕНИЕ"

# АИ-1. Латинские лексемы сравниваются с началом слова после разбиения имени по
# «_» и регистру: `hotel_id`, `HotelRoom`, `rooms` ловятся, `transport` и `mushroom` нет.
LATIN_LEXEMES = ("hotel", "sport", "room", "booking", "training", "guest")

# Русские лексемы с падежными окончаниями. Лексемы из контракта плюс однокоренные
# формы «бронирование», иначе обход тривиален.
CYRILLIC_LEXEMES: dict[str, str] = {
    "номер": r"номер(?:а|у|ом|е|ов|ам|ами|ах)?",
    "гость": r"гост(?:ь|я|ю|ем|е|и|ей|ям|ями|ях)",
    "бронь": r"брон(?:ь|и|ю|ью|ей|ям|ями|ях)|бронир\w*",
    "занятие": r"заняти(?:е|я|ю|ем|и|й|ям|ями|ях)",
    "абонемент": r"абонемент\w*",
}
# «номер» в обычной русской речи означает «number» («номер версии»). В прозе
# (комментарии, докстринги, строки с пробелами) его не проверяем, в именах и в
# однословных строках-ключах проверяем.
AMBIGUOUS_IN_PROSE = frozenset({"номер"})

# Единственное разрешённое место для `booking`: имя метода интерфейса в core/ports.
PORTS_DIR = ("core", "ports")
PORTS_ALLOWED_NAME = "create_booking"

# АИ-4.
PROFILE_DIR = ("core", "profile")
DYNAMIC_CODE_NAMES = frozenset({"eval", "exec", "compile"})
PROFILE_BANNED_IMPORTS = ("os", "subprocess", "pathlib", "socket", "requests", "django.db")

# АИ-8.
MONEY_WORDS = ("amount", "price", "cost", "sum", "total", "tariff")

# АИ-10.
ORG_KEYS = frozenset({"org_id", "organization_id"})
REQUEST_INPUT_ATTRS = frozenset({"data", "GET", "POST", "query_params"})
READ_METHODS = frozenset({"get", "getlist", "pop"})

# АИ-3.
API_DIR = ("api",)
API_BANNED_IMPORTS = ("axon.providers", "axon.adapters")

# Формат исключения.
MIN_REASON_LENGTH = 10
_ID = r"(?:АИ|AI)-\d+"
EXCEPTION_RE = re.compile(
    rf"^#\s*инвариант(?:\s+(?P<ids>{_ID}(?:\s*,\s*{_ID})*))?\s*:\s*разрешено"
    r"(?:\s*,\s*(?P<reason>\S.*?))?\s*$",
    re.IGNORECASE,
)
EXCEPTION_PREFIX_RE = re.compile(r"^#\s*инвариант\b", re.IGNORECASE)


# --------------------------------------------------------------------------------------
# Модель данных
# --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Violation:
    path: str  # путь относительно корня пакета axon, всегда через «/»
    line: int
    rule: str
    message: str
    anchor: int | None = None  # строка начала узла: на неё тоже действует исключение

    def format(self, prefix: str = "") -> str:
        return f"{prefix}{self.path}:{self.line}: [{self.rule}] {self.message}"


@dataclass(frozen=True)
class Marker:
    line: int
    rules: frozenset[str] | None  # None означает «любой инвариант»
    standalone: bool  # комментарий стоит на отдельной строке и действует на следующую


@dataclass(frozen=True)
class FileContext:
    parts: tuple[str, ...]  # путь относительно axon: ("core", "ports", "base.py")
    tree: ast.Module
    comments: tuple[tuple[int, str, bool], ...]  # (строка, текст без «#», отдельная ли)
    docstrings: frozenset[int]  # id() узлов-докстрингов

    @property
    def package(self) -> tuple[str, ...]:
        return (PACKAGE_NAME, *self.parts[:-1])

    def under(self, *prefix: str) -> bool:
        return self.parts[: len(prefix)] == prefix


# --------------------------------------------------------------------------------------
# Общие помощники
# --------------------------------------------------------------------------------------

_CAMEL_RE = re.compile(r"[A-Z]+(?![a-z])|[A-Z]?[a-z]+|\d+")


def split_words(name: str) -> list[str]:
    """`HotelRoom_id` -> ['hotel', 'room', 'id']."""
    words: list[str] = []
    for chunk in re.findall(r"[A-Za-z0-9]+", name):
        words.extend(w.lower() for w in _CAMEL_RE.findall(chunk))
    return words


def terminal_name(expr: ast.AST) -> str | None:
    """Последнее имя цепочки: `self.request` -> 'request'."""
    if isinstance(expr, ast.Name):
        return expr.id
    if isinstance(expr, ast.Attribute):
        return expr.attr
    return None


def matches_module(module: str, banned: str) -> bool:
    return module == banned or module.startswith(banned + ".")


def iter_import_targets(ctx: FileContext) -> Iterator[tuple[int, str]]:
    """Все имена модулей, к которым обращается файл: import, from, __import__, import_module.

    Для `from a import b` отдаются и `a`, и `a.b`: `b` может оказаться подмодулем.
    Относительные импорты приводятся к абсолютным по расположению файла.
    """
    for node in ast.walk(ctx.tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            base: list[str] = []
            if node.level:
                keep = max(len(ctx.package) - (node.level - 1), 0)
                base = list(ctx.package[:keep])
            if node.module:
                base += node.module.split(".")
            full = ".".join(base)
            if full:
                yield node.lineno, full
            for alias in node.names:
                if alias.name != "*":
                    yield node.lineno, ".".join([*base, alias.name])
        elif isinstance(node, ast.Call) and node.args:
            func_name = terminal_name(node.func)
            first = node.args[0]
            if (
                func_name in {"__import__", "import_module"}
                and isinstance(first, ast.Constant)
                and isinstance(first.value, str)
            ):
                yield node.lineno, first.value


# --------------------------------------------------------------------------------------
# АИ-1. Предметные лексемы в ядре
# --------------------------------------------------------------------------------------

_CYRILLIC_COMPILED = {
    lexeme: re.compile(rf"(?<![А-Яа-яЁё])(?:{pattern})(?![А-Яа-яЁё])", re.IGNORECASE)
    for lexeme, pattern in CYRILLIC_LEXEMES.items()
}
_PORTS_ALLOWED_RE = re.compile(rf"(?<![A-Za-z0-9_]){PORTS_ALLOWED_NAME}(?![A-Za-z0-9_])")


def find_lexemes(text: str, *, prose: bool) -> list[tuple[str, int]]:
    """Найти запрещённые лексемы в тексте. Возвращает (лексема, смещение)."""
    found: list[tuple[str, int]] = []
    for chunk in re.finditer(r"[A-Za-z]+", text):
        for word in _CAMEL_RE.findall(chunk.group()):
            lowered = word.lower()
            for lexeme in LATIN_LEXEMES:
                if lowered.startswith(lexeme):
                    found.append((lexeme, chunk.start()))
    for lexeme, regex in _CYRILLIC_COMPILED.items():
        if prose and lexeme in AMBIGUOUS_IN_PROSE:
            continue
        found.extend((lexeme, m.start()) for m in regex.finditer(text))
    return found


def _mask_allowed(text: str, ctx: FileContext) -> str:
    """В core/ports имя `create_booking` не проверяется (длина сохраняется ради смещений)."""
    if not ctx.under(*PORTS_DIR):
        return text
    return _PORTS_ALLOWED_RE.sub(lambda m: " " * len(m.group()), text)


def _node_identifiers(node: ast.AST) -> Iterator[str]:
    """Имена, которые вводит или использует узел."""
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
        yield node.name
    elif isinstance(node, ast.Name):
        yield node.id
    elif isinstance(node, ast.Attribute):
        yield node.attr
    elif isinstance(node, ast.arg):
        yield node.arg
    elif isinstance(node, ast.keyword):
        if node.arg:
            yield node.arg
    elif isinstance(node, ast.alias):
        yield node.name
        if node.asname:
            yield node.asname
    elif isinstance(node, ast.ImportFrom):
        if node.module:
            yield node.module
    elif isinstance(node, (ast.Global, ast.Nonlocal)):
        yield from node.names
    elif isinstance(node, ast.ExceptHandler):
        if node.name:
            yield node.name
    elif isinstance(node, (ast.MatchAs, ast.MatchStar)):
        if node.name:
            yield node.name
    elif isinstance(node, ast.MatchMapping):
        if node.rest:
            yield node.rest
    elif isinstance(node, (ast.TypeVar, ast.ParamSpec, ast.TypeVarTuple, ast.TypeAlias)):
        name = node.name.id if isinstance(node, ast.TypeAlias) else node.name
        yield name


def check_ai1_domain_lexemes(ctx: FileContext) -> Iterator[Violation]:
    if not ctx.under("core"):
        return
    path = "/".join(ctx.parts)

    for part in ctx.parts:  # имена каталогов и модулей
        stem = part.removesuffix(".py")
        for lexeme, _ in find_lexemes(stem, prose=False):
            yield Violation(path, 1, AI1, f"предметная лексема «{lexeme}» в имени «{part}»")

    for node in ast.walk(ctx.tree):
        line = getattr(node, "lineno", 1)
        for name in _node_identifiers(node):
            if ctx.under(*PORTS_DIR) and name == PORTS_ALLOWED_NAME:
                continue
            for lexeme, _ in find_lexemes(name, prose=False):
                yield Violation(path, line, AI1, f"предметная лексема «{lexeme}» в имени `{name}`")
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            yield from _string_lexemes(ctx, node, path)

    for line, text, _ in ctx.comments:
        for lexeme, _ in find_lexemes(_mask_allowed(text, ctx), prose=True):
            yield Violation(path, line, AI1, f"предметная лексема «{lexeme}» в комментарии")


def _string_lexemes(ctx: FileContext, node: ast.Constant, path: str) -> Iterator[Violation]:
    text = _mask_allowed(node.value, ctx)
    is_docstring = id(node) in ctx.docstrings
    prose = is_docstring or bool(text.strip()) and any(ch.isspace() for ch in text.strip())
    kind = "в докстринге" if is_docstring else "в строковом литерале"
    for lexeme, offset in find_lexemes(text, prose=prose):
        line = node.lineno + text.count("\n", 0, offset)
        yield Violation(
            path, line, AI1, f"предметная лексема «{lexeme}» {kind}", anchor=node.lineno
        )


# --------------------------------------------------------------------------------------
# АИ-3. api не импортирует providers и adapters
# --------------------------------------------------------------------------------------


def check_ai3_api_imports(ctx: FileContext) -> Iterator[Violation]:
    if not ctx.under(*API_DIR):
        return
    path = "/".join(ctx.parts)
    for line, module in iter_import_targets(ctx):
        for banned in API_BANNED_IMPORTS:
            if matches_module(module, banned):
                yield Violation(
                    path, line, AI3,
                    f"слой представления обращается к `{module}`: синхронный обработчик не "
                    f"должен видеть поставщика модели и адаптеры; ставьте задачу в очередь",
                )
                break


# --------------------------------------------------------------------------------------
# АИ-4. Интерпретатор профиля: нет исполнения кода и доступа к внешнему миру
# --------------------------------------------------------------------------------------


def check_ai4_profile_sandbox(ctx: FileContext) -> Iterator[Violation]:
    if not ctx.under(*PROFILE_DIR):
        return
    path = "/".join(ctx.parts)
    for node in ast.walk(ctx.tree):
        # `eval`, `exec`, `compile` как имена (вызов и присваивание псевдонима), а также
        # `builtins.eval`. Метод `re.compile` законен и не затрагивается.
        if isinstance(node, ast.Name) and node.id in DYNAMIC_CODE_NAMES:
            yield Violation(path, node.lineno, AI4, f"использование `{node.id}` в интерпретаторе профиля")
        elif (
            isinstance(node, ast.Attribute)
            and node.attr in DYNAMIC_CODE_NAMES
            and terminal_name(node.value) == "builtins"
        ):
            yield Violation(path, node.lineno, AI4, f"использование `builtins.{node.attr}`")
    for line, module in iter_import_targets(ctx):
        for banned in PROFILE_BANNED_IMPORTS:
            if matches_module(module, banned):
                yield Violation(path, line, AI4, f"импорт `{module}` запрещён в core/profile")
                break


# --------------------------------------------------------------------------------------
# АИ-8. Деньги не во float
# --------------------------------------------------------------------------------------


def is_money_name(name: str) -> bool:
    for word in split_words(name):
        for money in MONEY_WORDS:
            if word in (money, money + "s"):
                return True
            # `subtotal`, `unitprice`; для `sum` окончание не берём: `checksum` не деньги
            if money != "sum" and word.endswith(money):
                return True
    return False


def _is_float_field_call(expr: ast.AST | None) -> bool:
    return isinstance(expr, ast.Call) and terminal_name(expr.func) == "FloatField"


def _annotation_has_float(annotation: ast.AST) -> bool:
    for node in ast.walk(annotation):
        if isinstance(node, ast.Name) and node.id == "float":
            return True
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            try:
                inner = ast.parse(node.value, mode="eval")
            except SyntaxError:
                continue
            if _annotation_has_float(inner):
                return True
    return False


def _money_class_fields(cls: ast.ClassDef) -> Iterator[tuple[ast.stmt, str, ast.AST | None, ast.AST | None]]:
    """Поля класса с денежным именем: (узел, имя, аннотация, значение)."""
    for stmt in cls.body:
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            if is_money_name(stmt.target.id):
                yield stmt, stmt.target.id, stmt.annotation, stmt.value
        elif isinstance(stmt, ast.Assign):
            for target in stmt.targets:
                if isinstance(target, ast.Name) and is_money_name(target.id):
                    yield stmt, target.id, None, stmt.value


def check_ai8_money_float(ctx: FileContext) -> Iterator[Violation]:
    path = "/".join(ctx.parts)
    hint = "деньги хранятся целым числом минимальных единиц или Decimal с кодом валюты"
    for node in ast.walk(ctx.tree):
        if isinstance(node, ast.ClassDef):
            for stmt, name, annotation, value in _money_class_fields(node):
                if annotation is not None and _annotation_has_float(annotation):
                    yield Violation(path, stmt.lineno, AI8, f"поле `{name}` объявлено как float: {hint}")
                elif _is_float_field_call(value):
                    yield Violation(path, stmt.lineno, AI8, f"поле `{name}` объявлено как FloatField: {hint}")
        elif isinstance(node, ast.Tuple) and len(node.elts) == 2:
            # миграции: CreateModel(fields=[("amount", models.FloatField())])
            key, value = node.elts
            if _const_str(key) and is_money_name(_const_str(key) or "") and _is_float_field_call(value):
                yield Violation(path, node.lineno, AI8, f"поле `{_const_str(key)}` в миграции создано как FloatField")
        elif isinstance(node, ast.Call) and terminal_name(node.func) in {"AddField", "AlterField"}:
            kwargs = {kw.arg: kw.value for kw in node.keywords if kw.arg}
            name = _const_str(kwargs.get("name"))
            if name and is_money_name(name) and _is_float_field_call(kwargs.get("field")):
                yield Violation(path, node.lineno, AI8, f"поле `{name}` в миграции задано как FloatField")


def _const_str(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


# --------------------------------------------------------------------------------------
# АИ-10. Организация только из контекста; нет обхода менеджера тенанта
# --------------------------------------------------------------------------------------


def _is_request(expr: ast.AST) -> bool:
    name = terminal_name(expr)
    return name is not None and (name == "request" or name.endswith("_request"))


def _is_untrusted_source(expr: ast.AST) -> str | None:
    """Описание источника, если это `request.data`/`request.GET`/… или `kwargs`."""
    if isinstance(expr, ast.Attribute) and expr.attr in REQUEST_INPUT_ATTRS and _is_request(expr.value):
        return f"request.{expr.attr}"
    if terminal_name(expr) == "kwargs":
        return "kwargs"
    return None


def check_ai10_tenant_source(ctx: FileContext) -> Iterator[Violation]:
    if ctx.under("infra"):
        return
    path = "/".join(ctx.parts)
    why = "организация берётся только из сессии или токена (ADR-0013, К-10)"
    for node in ast.walk(ctx.tree):
        key, source = None, None
        if isinstance(node, ast.Subscript):
            key, source = _const_str(node.slice), _is_untrusted_source(node.value)
        elif (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in READ_METHODS
            and node.args
        ):
            key, source = _const_str(node.args[0]), _is_untrusted_source(node.func.value)
        if key in ORG_KEYS and source:
            yield Violation(path, node.lineno, AI10, f"чтение `{key}` из {source}: {why}")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and ctx.under(*API_DIR):
            yield from _handler_org_params(node, path, why)


def _handler_org_params(fn: ast.FunctionDef | ast.AsyncFunctionDef, path: str, why: str) -> Iterator[Violation]:
    """Обработчик (есть параметр `request`) с параметром `org_id`: он приходит из адреса."""
    names = [a.arg for a in (*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs)]
    if "request" not in names:
        return
    for name in names:
        if name in ORG_KEYS:
            yield Violation(path, fn.lineno, AI10, f"обработчик `{fn.name}` принимает `{name}` из запроса: {why}")


def check_ai10_all_objects(ctx: FileContext) -> Iterator[Violation]:
    if ctx.under("infra") or "migrations" in ctx.parts:
        return
    path = "/".join(ctx.parts)
    for node in ast.walk(ctx.tree):
        used = (isinstance(node, ast.Attribute) and node.attr == "all_objects") or (
            isinstance(node, ast.Name) and node.id == "all_objects" and isinstance(node.ctx, ast.Load)
        )
        if used:
            yield Violation(
                path, node.lineno, AI10,
                "обращение к `all_objects` в обход фильтра по организации; "
                "разрешено только в axon/infra и в миграциях",
            )


# --------------------------------------------------------------------------------------
# Реестр проверок
# --------------------------------------------------------------------------------------

Check = Callable[[FileContext], Iterable[Violation]]

# (инвариант, функция). Тест самопроверки требует хотя бы один «плохой» пример на каждую.
CHECKS: tuple[tuple[str, Check], ...] = (
    (AI1, check_ai1_domain_lexemes),
    (AI3, check_ai3_api_imports),
    (AI4, check_ai4_profile_sandbox),
    (AI8, check_ai8_money_float),
    (AI10, check_ai10_tenant_source),
    (AI10, check_ai10_all_objects),
)


# --------------------------------------------------------------------------------------
# Исключения
# --------------------------------------------------------------------------------------


def _normalize_rule(raw: str) -> str:
    return raw.strip().upper().translate(str.maketrans({"A": "А", "I": "И"}))


def parse_markers(
    comments: Iterable[tuple[int, str, bool]], path: str
) -> tuple[dict[int, list[Marker]], list[Violation]]:
    markers: dict[int, list[Marker]] = {}
    problems: list[Violation] = []
    for line, text, standalone in comments:
        full = "#" + text
        if not EXCEPTION_PREFIX_RE.match(full):
            continue
        match = EXCEPTION_RE.match(full)
        reason = (match.group("reason") or "").strip() if match else ""
        if not match or len(reason) < MIN_REASON_LENGTH:
            problems.append(Violation(
                path, line, RULE_EXCEPTION,
                f"исключение оформлено неверно или без причины (нужно «# инвариант: разрешено, "
                f"<причина от {MIN_REASON_LENGTH} символов>»): {full.strip()}",
            ))
            continue
        ids = match.group("ids")
        rules = frozenset(_normalize_rule(i) for i in ids.split(",")) if ids else None
        markers.setdefault(line, []).append(Marker(line, rules, standalone))
    return markers, problems


def is_suppressed(v: Violation, markers: dict[int, list[Marker]]) -> bool:
    if v.rule in (RULE_PARSE, RULE_EXCEPTION):
        return False  # сами исключения исключить нельзя
    lines = {v.line} | ({v.anchor} if v.anchor else set())
    for line in lines:
        candidates = markers.get(line, []) + [m for m in markers.get(line - 1, []) if m.standalone]
        if any(m.rules is None or v.rule in m.rules for m in candidates):
            return True
    return False


# --------------------------------------------------------------------------------------
# Разбор файла и запуск
# --------------------------------------------------------------------------------------


def _collect_comments(source: str) -> list[tuple[int, str, bool]]:
    comments: list[tuple[int, str, bool]] = []
    for tok in tokenize.generate_tokens(io.StringIO(source).readline):
        if tok.type == tokenize.COMMENT:
            standalone = tok.line[: tok.start[1]].strip() == ""
            comments.append((tok.start[0], tok.string[1:], standalone))
    return comments


def _collect_docstrings(tree: ast.Module) -> frozenset[int]:
    found: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            first = node.body[0] if node.body else None
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                found.add(id(first.value))
    return frozenset(found)


def build_context(source: str, relpath: str) -> FileContext:
    """Разобрать файл. Бросает SyntaxError, tokenize.TokenError или ValueError."""
    tree = ast.parse(source)
    comments = _collect_comments(source)
    parts = PurePosixPath(relpath).parts
    return FileContext(parts, tree, tuple(comments), _collect_docstrings(tree))


def lint_source(source: str, relpath: str) -> list[Violation]:
    """Проверить один файл. `relpath` задаётся от корня пакета axon: «core/ports/base.py»."""
    path = "/".join(PurePosixPath(relpath).parts)
    try:
        ctx = build_context(source, relpath)
    except (SyntaxError, tokenize.TokenError, ValueError) as exc:
        line = getattr(exc, "lineno", None) or 1
        return [Violation(path, line, RULE_PARSE, f"файл не разобран, инварианты не проверены: {exc}")]

    markers, problems = parse_markers(ctx.comments, path)
    raw = [v for _, check in CHECKS for v in check(ctx)]
    kept = [v for v in raw if not is_suppressed(v, markers)]
    unique = dict.fromkeys([*kept, *problems])  # убрать дубли, сохранив порядок
    return sorted(unique, key=lambda v: (v.line, v.rule, v.message))


def lint_project(root: Path) -> list[Violation]:
    package = root / PACKAGE_DIR
    violations: list[Violation] = []
    for file in sorted(package.rglob("*.py")):
        rel = file.relative_to(package).as_posix()
        try:
            source = file.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            violations.append(Violation(rel, 1, RULE_PARSE, f"файл не прочитан: {exc}"))
            continue
        violations.extend(lint_source(source, rel))
    return violations


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if hasattr(sys.stdout, "reconfigure"):  # консоль Windows может быть не в UTF-8
        sys.stdout.reconfigure(encoding="utf-8")
        sys.stderr.reconfigure(encoding="utf-8")
    if len(args) != 1:
        print("Использование: lint_invariants.py <корень проекта axon2>", file=sys.stderr)
        return 2
    root = Path(args[0])
    if not (root / PACKAGE_DIR).is_dir():
        print(f"Не найден каталог {root / PACKAGE_DIR}: укажите корень проекта axon2", file=sys.stderr)
        return 2

    violations = lint_project(root)
    prefix = f"{PACKAGE_DIR.as_posix()}/"
    for v in violations:
        print(v.format(prefix))
    if violations:
        rules = sorted({v.rule for v in violations})
        print(f"\nНарушений: {len(violations)} ({', '.join(rules)}). Сборка остановлена.")
        return 1
    print("Инварианты АИ-1, АИ-3, АИ-4, АИ-8, АИ-10: нарушений нет.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
