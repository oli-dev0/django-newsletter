from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import MailtrapWebhookEvent, NewsletterSite, Subscription


def process_mailtrap_unsubscribe_events(limit=500):
    processed = 0
    for event in MailtrapWebhookEvent.objects.filter(processed_at__isnull=True).order_by('received_at', 'pk')[:limit]:
        with transaction.atomic():
            locked = MailtrapWebhookEvent.objects.select_for_update().get(pk=event.pk)
            if locked.processed_at:
                continue
            if locked.event == 'unsubscribe' and locked.sending_stream == 'bulk':
                site = NewsletterSite.objects.filter(domain=locked.sending_domain_name).first()
                subscription = (
                    Subscription.objects.select_for_update()
                    .filter(newsletter_site=site, email=locked.email)
                    .first()
                    if site else None
                )
                if subscription and subscription.status != Subscription.Status.UNSUBSCRIBED:
                    subscription.status = Subscription.Status.UNSUBSCRIBED
                    subscription.unsubscribed_at = timezone.now()
                    subscription.save(update_fields=['status', 'unsubscribed_at', 'updated_at'])
            locked.processed_at = timezone.now()
            locked.save(update_fields=['processed_at'])
            processed += 1
    return processed


def cleanup_mailtrap_webhook_events():
    cutoff = timezone.now() - timedelta(days=settings.NEWSLETTER_PROVIDER_EVENT_RETENTION_DAYS)
    return MailtrapWebhookEvent.objects.filter(processed_at__lt=cutoff).delete()[0]
