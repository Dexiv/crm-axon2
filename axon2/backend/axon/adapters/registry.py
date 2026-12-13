"""Реестр предметных адаптеров (К-3, задача R3-60-10).

Ядру нужен ответ на два вопроса — есть ли адаптер и что он умеет, — и оно
задаёт их через порт `AdapterCatalog`. Отвечает этот реестр. Живёт он в
`adapters`, а не в ядре, потому что знает конкретные реализации, а ядру это
знание запрещено (АИ-1): импорт `adapters.*` в ядре ловит линтер.

Две вещи, которые реестр делает жёстко:

* **дубль пары «имя и версия» — ошибка при регистрации, а не молчаливая
  замена.** Два адаптера под одним именем означают, что неизвестно, какой из
  них исполнит операцию. Лучше не запуститься, чем работать наугад;
* **неизвестная пара — отказ `E_ADAPTER_UNAVAILABLE`, а не `None`.** Пустой
  ответ разошёлся бы по коду и всплыл далеко от причины.
"""

from __future__ import annotations

from axon.core.ports.domain_adapter import BaseDomainAdapter, Capability

CODE_ADAPTER_UNAVAILABLE = "E_ADAPTER_UNAVAILABLE"


class DuplicateAdapter(RuntimeError):
    """Пара «имя и версия» уже занята."""


class AdapterUnavailable(RuntimeError):
    """Адаптер с такой парой «имя и версия» не зарегистрирован."""

    def __init__(self, name: str, version: str) -> None:
        self.name = name
        self.version = version
        super().__init__(f"Адаптер {name} версии {version} не зарегистрирован")

    @property
    def code(self) -> str:
        return CODE_ADAPTER_UNAVAILABLE


class AdapterRegistry:
    """Реестр доступных адаптеров. Удовлетворяет порту `AdapterCatalog`."""

    def __init__(self) -> None:
        self._адаптеры: dict[tuple[str, str], type[BaseDomainAdapter]] = {}

    # — наполнение —

    def register(self, адаптер: type[BaseDomainAdapter]) -> None:
        имя = getattr(адаптер, "name", None)
        версия = getattr(адаптер, "version", None)
        if not isinstance(имя, str) or not isinstance(версия, str):
            raise ValueError(
                f"У адаптера {адаптер!r} не заданы строковые name и version: "
                f"по ним он находится в реестре (К-3)"
            )
        ключ = (имя, версия)
        если_занято = self._адаптеры.get(ключ)
        if если_занято is not None and если_занято is not адаптер:
            raise DuplicateAdapter(
                f"Адаптер {имя} {версия} уже зарегистрирован классом "
                f"{если_занято.__name__}: неизвестно, какой из двух исполнит операцию"
            )
        self._адаптеры[ключ] = адаптер

    def clear(self) -> None:
        """Опустошить реестр. Нужно тестам, чтобы прогоны не влияли друг на друга."""
        self._адаптеры.clear()

    # — порт AdapterCatalog —

    def is_available(self, name: str, version: str) -> bool:
        return (name, version) in self._адаптеры

    def capabilities(self, name: str, version: str) -> frozenset[str]:
        класс = self._адаптеры.get((name, version))
        if класс is None:
            return frozenset()
        return frozenset(str(с) for с in класс().capabilities())

    # — использование —

    def create(self, name: str, version: str) -> BaseDomainAdapter:
        класс = self._адаптеры.get((name, version))
        if класс is None:
            raise AdapterUnavailable(name, version)
        return класс()

    def available(self) -> list[tuple[str, str]]:
        return sorted(self._адаптеры)

    def __len__(self) -> int:
        return len(self._адаптеры)


# Общий реестр приложения. Наполняется из `ready()` приложения адаптеров:
# так ядро остаётся без единого импорта конкретной реализации.
registry = AdapterRegistry()
