from datetime import timedelta

from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.test import TestCase, override_settings
from django.utils import timezone

from post_office.models import STATUS, Email, Log

from apps.newsletter.email_rendering import (
    render_campaign_email,
    render_confirmation_email,
    sanitize_campaign_html,
)
from django.contrib.admin.widgets import AdminSplitDateTime

from apps.newsletter.forms import CampaignAdminForm, ScheduleCampaignForm, TestEmailForm
from apps.newsletter.models import (
    Campaign,
    CampaignDelivery,
    CampaignDeliveryAttempt,
    NewsletterDispatchLease,
    NewsletterSite,
    Subscription,
)
from apps.newsletter.post_office_backend import (
    defer_campaign_emails_over_capacity,
    record_campaign_delivery_attempts,
)
from apps.newsletter.services import (
    CampaignWorkflowError,
    acquire_dispatch_lease,
    cancel_scheduled_campaign,
    campaign_capacity_remaining,
    complete_finished_campaigns,
    confirm_subscription,
    delete_subscription_data,
    preview_campaign,
    queue_pending_campaign_deliveries,
    queue_test_campaign,
    reconcile_delivery_statuses,
    release_dispatch_lease,
    request_campaign_send,
    retry_failed_deliveries,
    renew_dispatch_lease,
    resend_subscription_confirmation,
    schedule_campaign,
    skip_queued_unsubscribed_deliveries,
    start_campaign,
    subscribe,
    unsubscribe,
)
from apps.newsletter.tokens import make_confirmation_token, make_unsubscribe_token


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
    },
)
class NewsletterServiceTests(TestCase):
    def make_site(self, slug='product_site', domain='product.localhost', *, double_opt_in=True):
        site = NewsletterSite.objects.create(
            site_slug=slug,
            name=slug.replace('_', ' ').title(),
            domain=domain,
            sender_name='Newsletter',
            sender_email='newsletter@example.com',
            double_opt_in=double_opt_in,
            public_description='Updates from this website.',
            confirmation_success_message='Your subscription is confirmed.',
            home_url=f'https://{domain}/',
            privacy_url=f'https://{domain}/privacy/',
            email_header_text='Newsletter',
            is_active=True,
        )
        return site

    def make_campaign(self, site):
        return Campaign.objects.create(
            newsletter_site=site,
            subject='A useful update',
            html_content='<h2>Hello</h2><p>Useful news.</p>',
            text_content='Hello\n\nUseful news.',
        )

    def make_active_subscribers(self, site, count):
        return [
            subscribe(site, f'person{number}@example.com').subscription
            for number in range(count)
        ]

    def test_site_activation_rejects_sender_not_in_allowlist(self):
        site = self.make_site()
        site.sender_email = 'other@example.com'
        with self.assertRaises(ValidationError):
            site.full_clean()

    def test_campaign_test_email_form_defaults_to_the_regular_test_recipient(self):
        form = TestEmailForm()

        self.assertEqual(form['recipient'].value(), 'admin@example.com')

    def test_campaign_schedule_form_uses_django_admin_date_time_shortcuts(self):
        form = ScheduleCampaignForm()

        self.assertIsInstance(form.fields['scheduled_for'].widget, AdminSplitDateTime)
        self.assertIn('admin/js/calendar', str(form.media))
        self.assertIn('admin/js/admin/DateTimeShortcuts', str(form.media))

    def test_site_validation_rejects_cross_site_urls_and_logo_without_alt_text(self):
        site = self.make_site()
        site.privacy_url = 'https://secondary.localhost/privacy/'
        site.email_logo_url = 'https://product.localhost/logo.png'

        with self.assertRaises(ValidationError) as raised:
            site.full_clean()

        self.assertIn('privacy_url', raised.exception.error_dict)
        self.assertIn('email_logo_alt', raised.exception.error_dict)

    def test_subscription_uniqueness_is_scoped_to_one_site(self):
        site_a = self.make_site()
        site_b = self.make_site('primary_site', 'localhost')
        Subscription.objects.create(newsletter_site=site_a, email='person@example.com')

        with self.assertRaises(IntegrityError), transaction.atomic():
            Subscription.objects.create(
                newsletter_site=site_a,
                email='person@example.com',
            )

        other_site = Subscription.objects.create(
            newsletter_site=site_b,
            email='person@example.com',
        )
        self.assertEqual(other_site.newsletter_site, site_b)

    def test_subscription_model_rejects_incompatible_lifecycle_timestamps(self):
        now = timezone.now()
        invalid_subscriptions = [
            Subscription(
                newsletter_site=self.make_site(),
                email='pending@example.com',
                status=Subscription.Status.PENDING,
                activated_at=now,
            ),
            Subscription(
                newsletter_site=NewsletterSite.objects.get(site_slug='product_site'),
                email='active@example.com',
                status=Subscription.Status.ACTIVE,
            ),
            Subscription(
                newsletter_site=NewsletterSite.objects.get(site_slug='product_site'),
                email='unsubscribed@example.com',
                status=Subscription.Status.UNSUBSCRIBED,
            ),
        ]

        for subscription in invalid_subscriptions:
            with self.subTest(status=subscription.status), self.assertRaises(ValidationError):
                subscription.full_clean()

    def test_double_opt_in_confirmation_is_site_scoped_and_idempotent(self):
        site_a = self.make_site()
        site_b = self.make_site('primary_site', 'localhost')
        pending = subscribe(site_a, ' Person@Example.com ')
        self.assertEqual(pending.subscription.status, Subscription.Status.PENDING)
        self.assertEqual(Email.objects.count(), 1)
        confirmation_email = Email.objects.get()
        self.assertEqual(confirmation_email.backend_alias, 'transactional')
        self.assertNotIn('unsubscribe', confirmation_email.message.lower())
        self.assertNotIn('unsubscribe', confirmation_email.html_message.lower())
        self.assertIn('24 hours', confirmation_email.message)
        token = make_confirmation_token(site_a.site_slug, pending.subscription.public_id, 1)

        confirmed = confirm_subscription(site_a, token)
        self.assertEqual(confirmed.code, 'confirmed')
        self.assertEqual(confirmed.subscription.email, 'person@example.com')
        self.assertEqual(confirm_subscription(site_a, token).code, 'already-confirmed')
        self.assertEqual(confirm_subscription(site_b, token).code, 'unavailable')
        self.assertEqual(subscribe(site_a, 'person@example.com').code, 'check-email')
        self.assertEqual(Email.objects.count(), 1)

    def test_pending_subscription_resend_invalidates_the_old_token(self):
        site = self.make_site()
        pending = subscribe(site, 'person@example.com')
        old_token = make_confirmation_token(
            site.site_slug,
            pending.subscription.public_id,
            pending.subscription.confirmation_version,
        )
        self.assertEqual(subscribe(site, 'person@example.com').code, 'check-email')
        self.assertEqual(Email.objects.count(), 1)
        pending.subscription.confirmation_requested_at = timezone.now() - timedelta(days=1, seconds=1)
        pending.subscription.save(update_fields=['confirmation_requested_at', 'updated_at'])
        self.assertEqual(subscribe(site, 'person@example.com').code, 'check-email')
        pending.subscription.refresh_from_db()
        self.assertEqual(pending.subscription.confirmation_version, 2)
        self.assertEqual(Email.objects.count(), 2)
        self.assertEqual(confirm_subscription(site, old_token).code, 'unavailable')

    def test_admin_confirmation_resend_immediately_issues_a_fresh_token(self):
        site = self.make_site()
        pending = subscribe(site, 'person@example.com').subscription
        old_token = make_confirmation_token(site.site_slug, pending.public_id, pending.confirmation_version)

        resent = resend_subscription_confirmation(pending)

        self.assertEqual(resent.confirmation_version, 2)
        self.assertEqual(Email.objects.count(), 2)
        self.assertEqual(confirm_subscription(site, old_token).code, 'unavailable')

    def test_unsubscribe_only_changes_the_matching_site(self):
        site_a = self.make_site()
        site_b = self.make_site('primary_site', 'localhost')
        first = subscribe(site_a, 'person@example.com')
        second = subscribe(site_b, 'person@example.com')
        first_token = make_confirmation_token(site_a.site_slug, first.subscription.public_id, 1)
        second_token = make_confirmation_token(site_b.site_slug, second.subscription.public_id, 1)
        confirm_subscription(site_a, first_token)
        confirm_subscription(site_b, second_token)
        unsubscribe_token = make_unsubscribe_token(site_a.site_slug, first.subscription.public_id)
        site_a.is_active = False
        site_a.save(update_fields=['is_active', 'updated_at'])
        self.assertEqual(unsubscribe(site_a, unsubscribe_token).code, 'unsubscribed')
        self.assertEqual(Subscription.objects.get(pk=second.subscription.pk).status, Subscription.Status.ACTIVE)
        self.assertEqual(unsubscribe(site_a, unsubscribe_token).code, 'already-unsubscribed')

    def test_campaign_snapshot_queue_and_test_are_separate(self):
        site = self.make_site(double_opt_in=False)
        subscriber = subscribe(site, 'person@example.com').subscription
        campaign = self.make_campaign(site)
        request_campaign_send(campaign)
        self.assertTrue(start_campaign(campaign))
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, Campaign.Status.SENDING)
        self.assertEqual(queue_pending_campaign_deliveries(), 1)
        self.assertEqual(CampaignDelivery.objects.count(), 1)
        self.assertEqual(CampaignDelivery.objects.get().status, CampaignDelivery.Status.QUEUED)
        self.assertEqual(CampaignDelivery.objects.get().post_office_email.backend_alias, 'bulk')
        self.assertEqual(queue_test_campaign(campaign, 'test@example.com').to, ['test@example.com'])
        self.assertEqual(Email.objects.order_by('-pk').first().backend_alias, 'bulk')
        test_email = Email.objects.order_by('-pk').first()
        self.assertIn('__unsubscribe_url__', test_email.html_message)
        self.assertNotIn('unsubscribe link is inactive', test_email.message.lower())
        self.assertEqual(CampaignDelivery.objects.count(), 1)
        preview = preview_campaign(campaign)
        self.assertIn('Newsletter', preview['html_message'])
        self.assertIn(
            '<a href="https://product.localhost/newsletter-unsubscribe-preview/" '
            'style="color:#a6abb3;font-size:13px;font-weight:400;text-decoration:underline;text-decoration-color:#7f858e;">Unsubscribe</a>',
            preview['html_message'],
        )
        self.assertNotIn('unsubscribe from this newsletter', preview['html_message'].lower())
        self.assertNotIn('Unsubscribe:', preview['message'])
        self.assertNotIn('newsletter-unsubscribe-preview', preview['message'])
        rendered = render_campaign_email(campaign, subscriber)
        self.assertIn('href="__unsubscribe_url__"', rendered['html_message'])
        self.assertEqual(subscriber.status, Subscription.Status.ACTIVE)

    def test_campaign_send_requires_an_eligible_recipient(self):
        site = self.make_site()
        campaign = self.make_campaign(site)
        with self.assertRaises(CampaignWorkflowError):
            request_campaign_send(campaign)
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, Campaign.Status.DRAFT)
        self.assertIn('No active subscribers', campaign.last_error)

    def test_campaign_cannot_be_requested_or_started_twice(self):
        site = self.make_site(double_opt_in=False)
        subscribe(site, 'person@example.com')
        campaign = self.make_campaign(site)

        request_campaign_send(campaign)
        with self.assertRaises(CampaignWorkflowError):
            request_campaign_send(campaign)

        self.assertTrue(start_campaign(campaign))
        self.assertFalse(start_campaign(campaign))
        self.assertEqual(campaign.deliveries.count(), 1)

    def test_campaign_queue_is_bounded_and_keeps_recipients_separate(self):
        site = self.make_site(double_opt_in=False)
        self.make_active_subscribers(site, 3)
        campaign = self.make_campaign(site)
        request_campaign_send(campaign)
        start_campaign(campaign)

        self.assertEqual(queue_pending_campaign_deliveries(limit=2), 2)
        self.assertEqual(
            campaign.deliveries.filter(status=CampaignDelivery.Status.PENDING).count(),
            1,
        )
        queued_emails = list(Email.objects.order_by('pk'))
        self.assertEqual(len(queued_emails), 2)
        self.assertTrue(all(len(email.to) == 1 for email in queued_emails))
        self.assertEqual(
            queued_emails[0].html_message,
            queued_emails[1].html_message,
        )

    def test_pending_delivery_with_nullable_subscription_relation_can_be_locked_and_queued(self):
        site = self.make_site(double_opt_in=False)
        subscribe(site, 'person@example.com')
        campaign = self.make_campaign(site)
        request_campaign_send(campaign)
        start_campaign(campaign)

        self.assertEqual(queue_pending_campaign_deliveries(), 1)

        delivery = CampaignDelivery.objects.get()
        self.assertEqual(delivery.status, CampaignDelivery.Status.QUEUED)
        self.assertIsNotNone(delivery.post_office_email_id)

    def test_campaign_uses_its_snapshot_after_site_branding_changes(self):
        site = self.make_site(double_opt_in=False)
        subscribe(site, 'person@example.com')
        campaign = self.make_campaign(site)
        request_campaign_send(campaign)
        start_campaign(campaign)

        site.email_header_text = 'Changed after campaign start'
        site.save(update_fields=['email_header_text', 'updated_at'])
        queue_pending_campaign_deliveries()

        queued_email = Email.objects.get()
        self.assertIn('Newsletter', queued_email.html_message)
        self.assertNotIn('Changed after campaign start', queued_email.html_message)

    def test_newsletter_emails_use_the_site_specific_email_families(self):
        expected_styles = {
            'product_site': ('#111213', '#c5ee71', '.showcase-email-confirm-button', True),
            'primary_site': ('#eef6ff', '#3170d4', '.primary-email-confirm-button', False),
        }
        for slug, domain in (('product_site', 'product.localhost'), ('primary_site', 'localhost')):
            with self.subTest(site=slug):
                site = self.make_site(slug, domain)
                campaign = self.make_campaign(site)
                confirmation = render_confirmation_email(
                    site,
                    Subscription(newsletter_site=site, email='person@example.com'),
                )

                for rendered in (render_campaign_email(campaign), confirmation):
                    html = rendered['html_message'].lower()
                    background, accent, _marker, has_gradient = expected_styles[slug]
                    self.assertIn(background, html)
                    self.assertIn(accent, html)
                    if has_gradient:
                        self.assertIn('linear-gradient', html)
                    else:
                        self.assertNotIn('linear-gradient', html)
                    self.assertNotIn('eyebrow', html)

                confirmation_html = confirmation['html_message'].lower()
                self.assertIn(expected_styles[slug][2], confirmation_html)
                self.assertIn('min-height:44px', confirmation_html)
                self.assertIn('line-height:44px', confirmation_html)
                self.assertIn('font-weight:800', confirmation_html)
                self.assertIn('>confirm</a>', confirmation_html)
                self.assertNotIn('>confirm your subscription</a>', confirmation_html)
                self.assertIn('font-size:12px', confirmation_html)
                color_scheme = 'light' if slug == 'primary_site' else 'dark'
                self.assertIn(f'<meta name="color-scheme" content="{color_scheme}">', confirmation_html)
                self.assertIn(f'<meta name="supported-color-schemes" content="{color_scheme}">', confirmation_html)
                self.assertNotIn(
                    '.primary-email-confirm-button' if slug == 'product_site' else '.showcase-email-confirm-button',
                    confirmation_html,
                )
                anchor_html = confirmation_html.split('<a ', 1)[1].split('</a>', 1)[0]
                self.assertIn(f'background:{expected_styles[slug][1]}', anchor_html)
                self.assertIn(f'background-color:{expected_styles[slug][1]}', anchor_html)
                self.assertIn(f'class="{expected_styles[slug][2][1:]}"', anchor_html)
                self.assertIn('border-radius:8px', anchor_html)

    def test_unsubscribed_recipient_is_skipped_before_queueing(self):
        site = self.make_site(double_opt_in=False)
        subscription = subscribe(site, 'person@example.com').subscription
        campaign = self.make_campaign(site)
        request_campaign_send(campaign)
        start_campaign(campaign)
        subscription.status = Subscription.Status.UNSUBSCRIBED
        subscription.unsubscribed_at = timezone.now()
        subscription.save(
            update_fields=['status', 'unsubscribed_at', 'updated_at'],
        )

        self.assertEqual(queue_pending_campaign_deliveries(), 0)

        delivery = campaign.deliveries.get()
        self.assertEqual(
            delivery.status,
            CampaignDelivery.Status.SKIPPED_UNSUBSCRIBED,
        )
        self.assertEqual(Email.objects.count(), 0)

    def test_reconciliation_completes_campaign_with_failure_summary(self):
        site = self.make_site(double_opt_in=False)
        self.make_active_subscribers(site, 2)
        campaign = self.make_campaign(site)
        request_campaign_send(campaign)
        start_campaign(campaign)
        queue_pending_campaign_deliveries()
        deliveries = list(campaign.deliveries.order_by('pk'))
        now = timezone.now()
        Email.objects.filter(pk=deliveries[0].post_office_email_id).update(
            status=STATUS.sent,
            last_updated=now,
        )
        failed_email = deliveries[1].post_office_email
        Email.objects.filter(pk=failed_email.pk).update(
            status=STATUS.failed,
            last_updated=now,
        )
        Log.objects.create(
            email=failed_email,
            status=STATUS.failed,
            exception_type='RuntimeError',
            message='Provider\nrejected   message',
        )

        self.assertEqual(reconcile_delivery_statuses(), 2)
        self.assertEqual(complete_finished_campaigns(), 1)

        campaign.refresh_from_db()
        deliveries = list(campaign.deliveries.order_by('pk'))
        self.assertEqual(campaign.status, Campaign.Status.COMPLETED_WITH_FAILURES)
        self.assertEqual(deliveries[0].status, CampaignDelivery.Status.SENT)
        self.assertEqual(deliveries[1].status, CampaignDelivery.Status.FAILED)
        self.assertEqual(
            deliveries[1].last_error_summary,
            'Provider rejected message',
        )

    def test_campaign_schedule_can_be_cancelled_before_it_starts(self):
        site = self.make_site()
        campaign = self.make_campaign(site)
        scheduled_for = timezone.now() + timedelta(hours=1)

        scheduled = schedule_campaign(campaign, scheduled_for)
        self.assertEqual(scheduled.status, Campaign.Status.SCHEDULED)

        cancelled = cancel_scheduled_campaign(scheduled)
        self.assertEqual(cancelled.status, Campaign.Status.DRAFT)
        self.assertIsNone(cancelled.scheduled_for)

    def test_inactive_site_prevents_a_scheduled_campaign_from_starting(self):
        site = self.make_site(double_opt_in=False)
        subscribe(site, 'person@example.com')
        campaign = self.make_campaign(site)
        campaign.status = Campaign.Status.SCHEDULED
        campaign.scheduled_for = timezone.now() - timedelta(minutes=1)
        campaign.save(update_fields=['status', 'scheduled_for', 'updated_at'])
        site.is_active = False
        site.save(update_fields=['is_active', 'updated_at'])

        self.assertFalse(start_campaign(campaign))

        campaign.refresh_from_db()
        self.assertEqual(campaign.status, Campaign.Status.DRAFT)
        self.assertIn('not available', campaign.last_error)
        self.assertEqual(campaign.deliveries.count(), 0)

    def test_queued_email_is_removed_if_subscriber_unsubscribes_before_send(self):
        site = self.make_site(double_opt_in=False)
        subscription = subscribe(site, 'person@example.com').subscription
        campaign = self.make_campaign(site)
        request_campaign_send(campaign)
        start_campaign(campaign)
        queue_pending_campaign_deliveries()
        delivery = campaign.deliveries.get()
        queued_email_id = delivery.post_office_email_id
        subscription.status = Subscription.Status.UNSUBSCRIBED
        subscription.unsubscribed_at = timezone.now()
        subscription.save(
            update_fields=['status', 'unsubscribed_at', 'updated_at'],
        )

        self.assertEqual(skip_queued_unsubscribed_deliveries(), 1)

        delivery.refresh_from_db()
        self.assertEqual(
            delivery.status,
            CampaignDelivery.Status.SKIPPED_UNSUBSCRIBED,
        )
        self.assertIsNone(delivery.post_office_email_id)
        self.assertFalse(Email.objects.filter(pk=queued_email_id).exists())

    def test_campaign_html_sanitizer_rejects_unsafe_markup(self):
        unsafe = '<p>Hello</p><script>alert(1)</script><a href="javascript:alert(1)">bad</a>'
        self.assertNotIn('<script', sanitize_campaign_html(unsafe))
        self.assertNotIn('javascript:', sanitize_campaign_html(unsafe))
        site = self.make_site()
        form = CampaignAdminForm(data={
            'newsletter_site': site.pk,
            'subject': 'Unsafe update',
            'html_content': unsafe,
            'text_content': 'Safe plain text.',
        })
        self.assertFalse(form.is_valid())
        self.assertIn('html_content', form.errors)

    def test_campaign_form_accepts_safe_links_without_sanitizer_rewrites(self):
        site = self.make_site()
        form = CampaignAdminForm(data={
            'newsletter_site': site.pk,
            'subject': 'A useful update',
            'html_content': '<p>Read <a href="https://example.com/news">the update</a>.</p>',
            'text_content': 'Read the update.',
        })

        self.assertTrue(form.is_valid(), form.errors)

    def test_campaign_form_accepts_safe_multiline_html_from_a_browser_textarea(self):
        site = self.make_site()
        form = CampaignAdminForm(data={
            'newsletter_site': site.pk,
            'subject': 'A useful update',
            'html_content': (
                '<h2>Test newsletter</h2>\r\n'
                '<p>Hello, this is a test email.</p>\r\n'
                '<p><a href="https://product.example.com">Test button</a></p>'
            ),
            'text_content': 'Test newsletter',
        })

        self.assertTrue(form.is_valid(), form.errors)
        self.assertNotIn('\r', form.cleaned_data['html_content'])

    @override_settings(
        NEWSLETTER_CAMPAIGN_DAILY_LIMIT=1,
        NEWSLETTER_CAMPAIGN_MONTHLY_LIMIT=10,
    )
    def test_actual_campaign_attempts_consume_capacity_and_survive_privacy_deletion(self):
        site = self.make_site(double_opt_in=False)
        subscription = subscribe(site, 'person@example.com').subscription
        campaign = self.make_campaign(site)
        request_campaign_send(campaign)
        start_campaign(campaign)
        queue_pending_campaign_deliveries()
        delivery = CampaignDelivery.objects.get()
        Log.objects.create(
            email=delivery.post_office_email,
            status=STATUS.failed,
            exception_type='TimeoutError',
            message='Timed out',
        )

        self.assertEqual(record_campaign_delivery_attempts(), 1)
        self.assertEqual(record_campaign_delivery_attempts(), 0)
        self.assertEqual(campaign_capacity_remaining(), 0)

        delete_subscription_data(subscription)

        self.assertEqual(CampaignDeliveryAttempt.objects.count(), 1)

    def test_campaign_retry_is_deferred_when_attempt_capacity_is_exhausted(self):
        site = self.make_site(double_opt_in=False)
        subscribe(site, 'person@example.com')
        campaign = self.make_campaign(site)
        request_campaign_send(campaign)
        start_campaign(campaign)
        queue_pending_campaign_deliveries()
        delivery = CampaignDelivery.objects.get()
        delivery.post_office_email.status = STATUS.requeued
        delivery.post_office_email.scheduled_time = timezone.now()
        delivery.post_office_email.save(
            update_fields=['status', 'scheduled_time', 'last_updated'],
        )

        self.assertEqual(defer_campaign_emails_over_capacity(0), 1)

        delivery.post_office_email.refresh_from_db()
        self.assertGreater(delivery.post_office_email.scheduled_time, timezone.now())
        self.assertEqual(delivery.post_office_email.scheduled_time.hour, 0)

    def test_manual_retry_waits_for_the_next_quota_checked_processor(self):
        site = self.make_site(double_opt_in=False)
        subscribe(site, 'person@example.com')
        campaign = self.make_campaign(site)
        request_campaign_send(campaign)
        start_campaign(campaign)
        queue_pending_campaign_deliveries()
        delivery = CampaignDelivery.objects.get()
        delivery.status = CampaignDelivery.Status.FAILED
        delivery.post_office_email.status = STATUS.failed
        delivery.post_office_email.save(update_fields=['status', 'last_updated'])
        delivery.save(update_fields=['status', 'updated_at'])
        campaign.status = Campaign.Status.COMPLETED_WITH_FAILURES
        campaign.save(update_fields=['status', 'updated_at'])

        self.assertEqual(retry_failed_deliveries(campaign), 1)

        delivery.post_office_email.refresh_from_db()
        self.assertGreater(delivery.post_office_email.scheduled_time, timezone.now())

    def test_dispatch_lease_renewal_and_expiry_preserve_token_ownership(self):
        token = acquire_dispatch_lease()
        self.assertIsNotNone(token)
        self.assertIsNone(acquire_dispatch_lease())
        NewsletterDispatchLease.objects.filter(name='default').update(
            locked_until=timezone.now() + timedelta(seconds=1),
        )

        self.assertTrue(renew_dispatch_lease(token))

        lease = NewsletterDispatchLease.objects.get(name='default')
        self.assertGreater(
            lease.locked_until,
            timezone.now() + timedelta(seconds=120),
        )
        NewsletterDispatchLease.objects.filter(name='default').update(
            locked_until=timezone.now() - timedelta(seconds=1),
        )
        replacement_token = acquire_dispatch_lease()
        self.assertIsNotNone(replacement_token)
        self.assertNotEqual(token, replacement_token)

        release_dispatch_lease(token)
        lease.refresh_from_db()
        self.assertEqual(lease.lease_token, replacement_token)

    def test_privacy_deletion_removes_queue_rows_but_keeps_delivery_history(self):
        site = self.make_site(double_opt_in=False)
        subscription = subscribe(site, 'person@example.com').subscription
        campaign = self.make_campaign(site)
        request_campaign_send(campaign)
        start_campaign(campaign)
        queue_pending_campaign_deliveries()
        delivery = CampaignDelivery.objects.get()
        queued_email_id = delivery.post_office_email_id
        delete_subscription_data(subscription)
        delivery.refresh_from_db()
        self.assertIsNone(delivery.subscription_id)
        self.assertIsNone(delivery.post_office_email_id)
        self.assertFalse(Subscription.objects.filter(pk=subscription.pk).exists())
        self.assertFalse(Email.objects.filter(pk=queued_email_id).exists())
