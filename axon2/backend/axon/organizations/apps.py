from django.apps import AppConfig


class OrganizationsConfig(AppConfig):
    name = "axon.organizations"
    label = "organizations"
    verbose_name = "Организации и пользователи"

    def ready(self) -> None:
        """Проверка ссылок на пользователя.

        Регистрируется здесь, а не в ядре: ядро о таблице пользователей не знает,
        отвечающий приходит сам (ADR-0005). Так же подписываются проекции.

        Условие по организации стоит в самом запросе, хотя политика построчной
        защиты базы отфильтровала бы чужого пользователя и без него (ADR-0023).
        Это сделано нарочно: проверка принадлежности, работающая только потому
        что включена защита в базе, перестанет работать молча, если защиту когда-
        нибудь отключат. Два независимых условия — одно в коде, одно в базе.
        """
        from axon.core.references import register
        from axon.core.tenancy import get_current_organization_id
        from axon.organizations.models import User

        def user_in_current_organization(value: str) -> bool:
            organization_id = get_current_organization_id()
            if organization_id is None:
                # Назначить сотрудника вне контекста организации нельзя: неизвестно,
                # с чем сверять. Системный контекст сюда тоже не подходит — он
                # означает «поверх всех организаций», а у ссылки организация одна.
                return False
            return User.objects.filter(
                pk=value, organization_id=organization_id
            ).exists()

        register("user", user_in_current_organization)
