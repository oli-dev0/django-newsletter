from datetime import timedelta
from io import StringIO
from unittest.mock import patch

from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.newsletter.models import NewsletterSite, SubscriptionAttempt
from apps.newsletter.services import acquire_dispatch_lease, release_dispatch_lease


@override_settings(
    NEWSLETTER_DELIVERY_ENABLED=True,
    NEWSLETTER_ALLOWED_FROM_ADDRESSES=['newsletter@example.com'],
    POST_OFFICE={
        'BACKENDS': {
            'default': 'django.core.mail.backends.locmem.EmailBackend',
            'transactional': 'django.core.mail.backends.locmem.EmailBackend',
            'bulk': 'django.core.mail.backends.locmem.EmailBackend',
        },
        'BATCH_SIZE': 25,
        'SENDING_ORDER': ['-priority', 'scheduled_time', 'created'],
    },
)
class NewsletterCommandTests(TestCase):
    def make_site(self):
        return NewsletterSite.objects.create(
            site_slug='product_site',
            name='Product Site',
            domain='product.localhost',
            sender_name='Product Site',
            sender_email='newsletter@example.com',
            home_url='https://product.localhost/',
            privacy_url='https://product.localhost/legal/',
            email_header_text='Product Site',
            is_active=True,
        )

    def test_processor_exits_without_sending_while_lease_is_held(self):
        lease_token = acquire_dispatch_lease()
        self.addCleanup(release_dispatch_lease, lease_token)
        output = StringIO()

        with patch(
            'apps.newsletter.management.commands.process_newsletter_mail.send_one_bounded_batch'
        ) as send_batch:
            call_command('process_newsletter_mail', stdout=output)

        send_batch.assert_not_called()
        self.assertIn(
            'Another newsletter processor holds the lease.',
            output.getvalue(),
        )

    def test_processor_releases_lease_when_batch_send_fails(self):
        with patch(
            'apps.newsletter.management.commands.process_newsletter_mail.send_one_bounded_batch',
            side_effect=RuntimeError('simulated provider failure'),
        ):
            with self.assertRaisesMessage(
                RuntimeError,
                'simulated provider failure',
            ):
                call_command('process_newsletter_mail')

        replacement_token = acquire_dispatch_lease()
        self.assertIsNotNone(replacement_token)
        release_dispatch_lease(replacement_token)

    def test_cleanup_command_removes_only_expired_throttle_evidence(self):
        site = self.make_site()
        expired = SubscriptionAttempt.objects.create(
            newsletter_site=site,
            email_hash='a' * 64,
            client_ip_hash='b' * 64,
        )
        recent = SubscriptionAttempt.objects.create(
            newsletter_site=site,
            email_hash='c' * 64,
            client_ip_hash='d' * 64,
        )
        SubscriptionAttempt.objects.filter(pk=expired.pk).update(
            created_at=timezone.now() - timedelta(hours=49),
        )
        output = StringIO()

        with patch(
            'apps.newsletter.services.cleanup_post_office',
            return_value=(3, 1),
        ):
            call_command('cleanup_newsletter_data', stdout=output)

        self.assertFalse(
            SubscriptionAttempt.objects.filter(pk=expired.pk).exists(),
        )
        self.assertTrue(
            SubscriptionAttempt.objects.filter(pk=recent.pk).exists(),
        )
        self.assertIn(
            'Deleted 1 subscription-attempt rows, 3 Post Office emails, 1 attachments, and 0 Mailtrap webhook events.',
            output.getvalue(),
        )
