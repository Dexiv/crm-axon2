from django.apps import AppConfig


class ProvidersConfig(AppConfig):
    name = "axon.providers"
    label = "providers"
    verbose_name = "Поставщики языковой модели"

    def ready(self) -> None:
        """Регистрация поставщиков в реестре (ADR-0003, АИ-3).

        Поставщики регистрируются сами, из своего приложения: ядро знает
        протокол и ни одной реализации, а оркестратор выбирает поставщика
        значением настройки. Третья реализация — второй внешний поставщик или
        локальная модель — добавляется строкой здесь и ничем больше (ТЗ 3.2.2).
        """
        from axon.providers.fake.provider import FakeProvider
        from axon.providers.gemini.provider import GeminiProvider
        from axon.providers.openrouter.provider import OpenRouterProvider
        from axon.providers.registry import registry

        registry.register(FakeProvider)
        registry.register(GeminiProvider)
        registry.register(OpenRouterProvider)
