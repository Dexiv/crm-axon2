from django.apps import AppConfig


class HotelConfig(AppConfig):
    name = "axon.adapters.hotel"
    label = "hotel"
    verbose_name = "Адаптер размещения"

    def ready(self) -> None:
        """Регистрация адаптера в реестре (К-3, АИ-1).

        Регистрируется сам адаптер, а не ядро его импортирует: ядру знать
        реализации запрещено, и запрет проверяется контрактом зависимостей.
        Поэтому «подключить новый вид бизнеса» — это новый пакет и строка в
        списке приложений, без единой правки ядра.
        """
        from axon.adapters.hotel.adapter import HotelAdapter
        from axon.adapters.registry import registry

        registry.register(HotelAdapter)
