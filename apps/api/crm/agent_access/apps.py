from django.apps import AppConfig


class CrmAgentAccessConfig(AppConfig):
    name = "crm.agent_access"
    label = "crm_agent_access"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        from crm.agent_access import emails

        emails.register_action_kinds()
