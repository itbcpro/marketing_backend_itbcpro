from django.apps import AppConfig


class CrmSendingConfig(AppConfig):
    name = "crm.sending"
    label = "crm_sending"
    default_auto_field = "django.db.models.BigAutoField"

    def ready(self) -> None:
        from crm.channels.default_email import default_email_adapter
        from crm.channels.instagram_dm import InstagramAdapter
        from crm.channels.mailbox import MailboxAdapter
        from crm.channels.meta_channels import MetaMessengerAdapter, MetaWhatsAppAdapter
        from crm.channels.twilio_sms import TwilioSmsAdapter
        from crm.channels.twilio_voice import TwilioVoiceAdapter
        from crm.consent import services as consent
        from crm.consent.models import Channel
        from crm.sending import registry, suppression

        consent.on_opt_out(suppression.block_on_opt_out)

        registry.register(Channel.EMAIL, default_email_adapter)
        registry.register_account_adapter("mailbox", MailboxAdapter)
        registry.register(Channel.SMS, TwilioSmsAdapter)
        registry.register(Channel.WHATSAPP, MetaWhatsAppAdapter)
        registry.register(Channel.MESSENGER, MetaMessengerAdapter)
        registry.register(Channel.INSTAGRAM, InstagramAdapter)
        registry.register(Channel.VOICE, TwilioVoiceAdapter)
