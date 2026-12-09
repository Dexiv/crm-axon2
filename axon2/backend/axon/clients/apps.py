from django.apps import AppConfig


class ClientsConfig(AppConfig):
    name = "axon.clients"
    label = "clients"
    verbose_name = "Карточки клиентов и сессии веб-чата"

    def ready(self) -> None:
        """Проверка ссылок на карточку клиента (ISO-06, журнал Р-24).

        До появления этой модели ссылку `client_id` сверять было не с чем, и
        проверка в `Dialog.open` отсутствовала осознанно. Теперь есть с чем.
        """
        from axon.clients.models import Client
        from axon.core.references import register
        from axon.core.tenancy import get_current_organization_id

        def client_in_current_organization(value: str) -> bool:
            organization_id = get_current_organization_id()
            if organization_id is None:
                return False
            return Client.objects.filter(
                pk=value, organization_id=organization_id
            ).exists()

        register("client", client_in_current_organization)
