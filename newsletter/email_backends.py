from django.conf import settings
from django.core.mail.backends.smtp import EmailBackend as SMTPEmailBackend


class _MailtrapSMTPEmailBackend(SMTPEmailBackend):
    settings_prefix = ''

    def __init__(self, fail_silently=False, **kwargs):
        prefix = self.settings_prefix
        super().__init__(
            fail_silently=fail_silently,
            host=getattr(settings, f'{prefix}_HOST'),
            port=getattr(settings, f'{prefix}_PORT'),
            username=getattr(settings, f'{prefix}_USERNAME'),
            password=getattr(settings, f'{prefix}_PASSWORD'),
            use_tls=getattr(settings, f'{prefix}_USE_TLS'),
            use_ssl=getattr(settings, f'{prefix}_USE_SSL'),
            timeout=getattr(settings, f'{prefix}_TIMEOUT'),
            **kwargs,
        )


class TransactionalEmailBackend(_MailtrapSMTPEmailBackend):
    settings_prefix = 'EMAIL_TRANSACTIONAL'


class BulkEmailBackend(_MailtrapSMTPEmailBackend):
    settings_prefix = 'EMAIL_BULK'
