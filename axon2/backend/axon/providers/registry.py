"""Реестр поставщиков языковой модели (ADR-0003, задача R4-60-01).

Устроен так же, как реестр предметных адаптеров, и по той же причине: ядро знает
протокол, а какие реализации существуют — дело реестра, который живёт снаружи.
Оркестратор хода выбирает поставщика **значением настройки**, без единой ветки
«если это Gemini, то…»: иначе замена поставщика перестала бы быть заменой
настройки и стала бы правкой кода (ТЗ 3.2.2).

Отличие от реестра адаптеров одно, и оно существенно: адаптер ищется по паре
«имя и версия», потому что диалог закреплён за версией профиля, и старая версия
адаптера нужна, пока на ней есть живые разговоры (АИ-6). Поставщик ищется только
по имени: версия модели — это настройка внутри реализации (`provider.model`), и
она пишется в журнал каждого вызова, а не выбирается при поиске.
"""

from __future__ import annotations

from axon.core.ports.llm_provider import LlmProvider

CODE_MODEL_UNAVAILABLE = "E_MODEL_UNAVAILABLE"


class DuplicateProvider(RuntimeError):
    """Имя поставщика уже занято: неизвестно, какой из двух исполнит вызов."""


class ProviderUnavailable(RuntimeError):
    """Поставщика с таким именем нет в реестре."""

    def __init__(self, name: str, известные: tuple[str, ...] = ()) -> None:
        self.name = name
        self.известные = известные
        super().__init__(
            f"Поставщик модели {name!r} не зарегистрирован. "
            f"Зарегистрированные: {известные or '—'}"
        )

    @property
    def code(self) -> str:
        return CODE_MODEL_UNAVAILABLE


class ProviderRegistry:
    """Реестр доступных поставщиков модели."""

    def __init__(self) -> None:
        self._поставщики: dict[str, type[LlmProvider]] = {}

    def register(self, поставщик: type[LlmProvider]) -> None:
        имя = getattr(поставщик, "name", None)
        if not isinstance(имя, str) or not имя:
            raise ValueError(
                f"У поставщика {поставщик!r} не задано строковое name: по нему "
                f"он находится в реестре (ADR-0003)"
            )
        занято = self._поставщики.get(имя)
        if занято is not None and занято is not поставщик:
            raise DuplicateProvider(
                f"Поставщик {имя} уже зарегистрирован классом {занято.__name__}: "
                f"неизвестно, какой из двух исполнит вызов"
            )
        self._поставщики[имя] = поставщик

    def clear(self) -> None:
        """Опустошить реестр. Нужно тестам, чтобы прогоны не влияли друг на друга."""
        self._поставщики.clear()

    def is_available(self, name: str) -> bool:
        return name in self._поставщики

    def create(self, name: str, **kwargs) -> LlmProvider:
        класс = self._поставщики.get(name)
        if класс is None:
            raise ProviderUnavailable(name, self.available())
        return класс(**kwargs)

    def available(self) -> tuple[str, ...]:
        return tuple(sorted(self._поставщики))

    def __len__(self) -> int:
        return len(self._поставщики)


#: Общий реестр приложения. Наполняется из `ready()` приложения поставщиков.
registry = ProviderRegistry()
