from django.apps import AppConfig


class EventsConfig(AppConfig):
    name = "axon.core.events"
    label = "events"
    verbose_name = "Журнал событий"

    def ready(self) -> None:
        """Проверка ссылок на агрегаты.

        Отвечает журнал: существование агрегата — это наличие у него событий, а
        выборка событий уже отфильтрована организацией. Поэтому агрегат чужой
        организации неотличим от несуществующего и здесь, без отдельного условия
        по организации.

        Виды агрегатов знает журнал, а не модуль ссылок: иначе ядру пришлось бы
        держать список видов в двух местах.

        Зарегистрирован только диалог: больше ни на один агрегат сейчас никто не
        ссылается. Проверяющий «на будущее» — это код, который никто не вызывает
        и никто не проверяет; он добавляется вместе с первой ссылкой.
        """
        from axon.core.events.models import current_version
        from axon.core.references import register

        def dialog_in_current_organization(value: str) -> bool:
            return current_version("dialog", value) > 0

        register("dialog", dialog_in_current_organization)
