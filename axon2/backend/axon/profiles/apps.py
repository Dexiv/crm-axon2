from django.apps import AppConfig


class ProfilesConfig(AppConfig):
    name = "axon.profiles"
    label = "profiles"
    verbose_name = "Профили бизнеса и их версии"

    def ready(self) -> None:
        """Проверка ссылок на версию профиля (ISO-06, журнал Р-24).

        Это последняя из пяти ссылок пункта Р-24. До появления модели
        `ProfileVersion` сверять её было не с чем: идентификатор ни в одной
        организации ни на что не указывал, и «чужой» от «выдуманного» не
        отличался в принципе. Теперь отличается.

        Проверяющий регистрируется отсюда, а не из ядра: ядро о таблице версий
        не знает и знать не должно (ADR-0005). Так же приходят проверяющие
        диалога, пользователя и карточки клиента.

        Условие по организации стоит в самом запросе, хотя политика построчной
        защиты базы отфильтровала бы чужую версию и без него. Это нарочно:
        проверка, работающая только потому что включена защита в базе,
        перестанет работать молча, если защиту когда-нибудь отключат.
        """
        from axon.core.references import register
        from axon.core.tenancy import get_current_organization_id
        from axon.profiles.models import ProfileVersion, SandboxSnapshot

        def profile_version_in_current_organization(value: str) -> bool:
            organization_id = get_current_organization_id()
            if organization_id is None:
                # Вне контекста организации сверять не с чем: у ссылки
                # организация одна, а системный контекст означает «поверх всех».
                return False
            # Ссылка указывает либо на опубликованную версию, либо на снимок
            # черновика для песочницы (ADR-0025). Диалог ссылается на оба одним
            # и тем же полем: второе поле означало бы, что каждый читатель
            # диалога обязан знать про оба и выбирать нужное, а читателей у
            # него много.
            if ProfileVersion.objects.filter(
                pk=value, organization_id=organization_id
            ).exists():
                return True
            return SandboxSnapshot.objects.filter(
                pk=value, organization_id=organization_id
            ).exists()

        register("profile_version", profile_version_in_current_organization)
