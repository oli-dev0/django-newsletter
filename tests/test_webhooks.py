import hashlib
import hmac
import json

from django.test import TestCase, override_settings
from django.utils import timezone

from apps.newsletter.models import MailtrapWebhookEvent, NewsletterSite
from apps.newsletter.services import subscribe
from apps.newsletter.webhook_services import process_mailtrap_unsubscribe_events


@override_settings(
    NEWSLETTER_DELIVERY_ENABLED=True,
    NEWSLETTER_ALLOWED_FROM_ADDRESSES=['newsletter@example.com'],
    NEWSLETTER_MAILTRAP_WEBHOOK_ENABLED=True,
    NEWSLETTER_MAILTRAP_WEBHOOK_SECRET='a' * 32,
)
class MailtrapWebhookTests(TestCase):
    def setUp(self):
        self.site = NewsletterSite.objects.create(
            site_slug='product_site',
            name='Product Site',
            domain='product.example.com',
            sender_name='Product Site',
            sender_email='newsletter@example.com',
            home_url='https://product.example.com/',
            privacy_url='https://product.example.com/legal/',
            email_header_text='Product Site',
            is_active=True,
            double_opt_in=False,
        )
        self.subscription = subscribe(self.site, 'person@example.com').subscription

    def _post(self, events, *, signature=None):
        body = '\n'.join(json.dumps(event, separators=(',', ':')) for event in events).encode()
        return self._post_body(body, signature=signature)

    def _post_body(self, body, *, signature=None):
        signature = signature or hmac.new(b'a' * 32, body, hashlib.sha256).hexdigest()
        return self.client.post(
            '/webhooks/mailtrap/',
            body,
            content_type='application/jsonl',
            headers={'Mailtrap-Signature': signature},
        )

    def _post_json_envelope(self, events):
        body = json.dumps({'events': events}, separators=(',', ':')).encode()
        return self._post_body(body)

    def _event(self, **overrides):
        event = {
            'event_id': 'event-1',
            'event': 'unsubscribe',
            'sending_stream': 'bulk',
            'email': 'PERSON@example.com',
            'sending_domain_name': 'product.example.com',
            'timestamp': int(timezone.now().timestamp()),
        }
        event.update(overrides)
        return event

    def test_signed_bulk_unsubscribe_event_is_accepted_and_processed_idempotently(self):
        response = self._post([self._event()])

        self.assertEqual(response.status_code, 200)
        self.assertEqual(process_mailtrap_unsubscribe_events(), 1)
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.status, self.subscription.Status.UNSUBSCRIBED)
        self.assertIsNotNone(self.subscription.unsubscribed_at)
        self.assertEqual(process_mailtrap_unsubscribe_events(), 0)
        self.assertEqual(MailtrapWebhookEvent.objects.count(), 1)

    def test_json_envelope_from_mailtrap_is_accepted(self):
        response = self._post_json_envelope([self._event()])

        self.assertEqual(response.status_code, 200)
        self.assertEqual(process_mailtrap_unsubscribe_events(), 1)
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.status, self.subscription.Status.UNSUBSCRIBED)

    def test_invalid_signature_does_not_store_or_process_event(self):
        response = self._post([self._event()], signature='0' * 64)

        self.assertEqual(response.status_code, 400)
        self.assertEqual(MailtrapWebhookEvent.objects.count(), 0)
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.status, self.subscription.Status.ACTIVE)

    def test_transactional_event_is_accepted_but_does_not_unsubscribe(self):
        response = self._post([self._event(sending_stream='transactional')])

        self.assertEqual(response.status_code, 200)
        self.assertEqual(process_mailtrap_unsubscribe_events(), 1)
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.status, self.subscription.Status.ACTIVE)

    def test_domain_and_email_scope_the_unsubscribe_to_one_subscription(self):
        other_site = NewsletterSite.objects.create(
            site_slug='primary_site',
            name='Primary',
            domain='primary.example.com',
            sender_name='Primary',
            sender_email='newsletter@example.com',
            home_url='https://primary.example.com/',
            privacy_url='https://primary.example.com/privacy/',
            email_header_text='Primary',
            is_active=True,
            double_opt_in=False,
        )
        other_subscription = subscribe(other_site, 'person@example.com').subscription

        self._post([self._event()])
        process_mailtrap_unsubscribe_events()

        other_subscription.refresh_from_db()
        self.assertEqual(other_subscription.status, other_subscription.Status.ACTIVE)
