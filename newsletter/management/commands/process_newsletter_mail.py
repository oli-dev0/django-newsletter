import logging
from threading import Event, Thread

from django.conf import settings
from django.db import close_old_connections
from django.core.management.base import BaseCommand
from django.utils import timezone

from apps.newsletter.post_office_backend import (
    defer_campaign_emails_over_capacity,
    record_campaign_delivery_attempts,
    send_one_bounded_batch,
)
from apps.newsletter.services import (
    acquire_dispatch_lease,
    campaign_capacity_remaining,
    complete_finished_campaigns,
    queue_pending_campaign_deliveries,
    reconcile_delivery_statuses,
    release_dispatch_lease,
    renew_dispatch_lease,
    skip_queued_unsubscribed_deliveries,
    start_due_campaigns,
)
from apps.newsletter.webhook_services import process_mailtrap_unsubscribe_events


logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = 'Start due newsletter campaigns, queue a bounded batch, and reconcile delivery outcomes.'

    @staticmethod
    def _keep_lease_alive(stop_event, lease_token):
        interval = max(1, settings.NEWSLETTER_DISPATCH_LEASE_SECONDS // 3)
        close_old_connections()
        try:
            while not stop_event.wait(interval):
                try:
                    if not renew_dispatch_lease(lease_token):
                        logger.error('Newsletter processor lost its dispatch lease.')
                        return
                except Exception:
                    logger.exception('Newsletter dispatch lease renewal failed.')
                    close_old_connections()
        finally:
            close_old_connections()

    def handle(self, *args, **options):
        processed_webhooks = process_mailtrap_unsubscribe_events()
        if not settings.NEWSLETTER_DELIVERY_ENABLED:
            self.stdout.write(f'Newsletter delivery is disabled; processed {processed_webhooks} provider events.')
            return

        lease_token = acquire_dispatch_lease()
        if lease_token is None:
            self.stdout.write('Another newsletter processor holds the lease.')
            return

        heartbeat_stop = Event()
        heartbeat = Thread(
            target=self._keep_lease_alive,
            args=(heartbeat_stop, lease_token),
            name='newsletter-dispatch-lease',
            daemon=True,
        )
        heartbeat.start()
        now = timezone.now()
        try:
            recorded_before = record_campaign_delivery_attempts()
            started = start_due_campaigns(now)
            capacity = campaign_capacity_remaining(now)
            queue_limit = min(settings.NEWSLETTER_CAMPAIGN_BATCH_SIZE, capacity)
            queued = queue_pending_campaign_deliveries(queue_limit) if queue_limit else 0
            skipped = skip_queued_unsubscribed_deliveries()
            deferred = defer_campaign_emails_over_capacity(capacity, now=now)
            sent, failed, requeued = send_one_bounded_batch()
            recorded_after = record_campaign_delivery_attempts()
            reconciled = reconcile_delivery_statuses()
            completed = complete_finished_campaigns()
            self.stdout.write(
                f'Processed {processed_webhooks} provider events; started {started}; queued {queued}; skipped {skipped}; deferred {deferred}; '
                f'Post Office sent {sent}, failed {failed}, requeued {requeued}; '
                f'recorded attempts {recorded_before + recorded_after}; '
                f'reconciled {reconciled}; completed {completed}.'
            )
        finally:
            heartbeat_stop.set()
            heartbeat.join(timeout=1)
            release_dispatch_lease(lease_token)
