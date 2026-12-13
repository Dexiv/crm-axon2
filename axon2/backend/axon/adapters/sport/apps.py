from django.apps import AppConfig


class SportConfig(AppConfig):
    name = "axon.adapters.sport"
    label = "sport"
    verbose_name = "Адаптер занятий и абонементов"

    def ready(self) -> None:
        """Регистрация адаптера в реестре (К-3, АИ-1).

        Второй адаптер появился ровно так же, как появится третий: своим
        пакетом и своей строкой в списке приложений. Ни ядро, ни общая часть
        адаптеров при его добавлении не правились — это и есть критерий 60.5.
        """
        from axon.adapters.registry import registry
        from axon.core.ports.adapter_catalog import set_default_catalog
        from axon.adapters.sport.adapter import SportAdapter

        registry.register(SportAdapter)
        # Реестр называет себя каталогом приложения: службы профиля
        # спрашивают каталог у ядра, а не импортируют адаптеры, —
        # иначе обработчик HTTP увидел бы их по цепочке (АИ-3).
        set_default_catalog(registry)
