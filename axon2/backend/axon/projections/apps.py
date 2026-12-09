from django.apps import AppConfig


class ProjectionsConfig(AppConfig):
    name = "axon.projections"
    label = "projections"
    verbose_name = "Модели чтения"

    def ready(self) -> None:
        """Подписка на запись событий.

        Регистрируется здесь, а не в ядре: ядро о проекциях не знает, подписчик
        приходит сам. Так сохраняется направление зависимостей из ADR-0005.
        """
        from axon.core.events.models import subscribe
        from axon.projections.projector import handle

        subscribe(handle)
