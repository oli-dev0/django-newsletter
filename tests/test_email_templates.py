from copy import deepcopy
from datetime import timedelta
from pathlib import Path

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.test import RequestFactory, TestCase, override_settings
from django.utils import timezone
from post_office.models import Email

from apps.newsletter.admin import NewsletterSiteAdmin
from apps.newsletter.email_rendering import (
    build_rendering_snapshot,
    get_template_availability,
    render_campaign_email,
    render_confirmation_email,
    render_template_preview,
)
from apps.newsletter.email_templates import (
    NewsletterEmailTemplateError,
    get_email_template_identity,
    render_email_template,
    resolve_email_template,
)
from apps.newsletter.models import Campaign, CampaignDelivery, NewsletterSite, Subscription
from apps.newsletter.selectors import get_dashboard_readiness_summary
from apps.newsletter.services import (
    CAMPAIGN_TEMPLATE_UNAVAILABLE_ERROR,
    CampaignWorkflowError,
    NewsletterConfigurationError,
    preview_campaign,
    queue_pending_campaign_deliveries,
    queue_test_campaign,
    request_campaign_send,
    retry_failed_deliveries,
    schedule_campaign,
    start_campaign,
    subscribe,
)


TEST_TEMPLATE_DIR = Path(__file__).parent / 'templates'


@override_settings(
    DEBUG=True,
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
class NewsletterEmailTemplateTests(TestCase):
    def make_site(self, slug='product_site', domain='product.localhost', *, name=None, double_opt_in=False):
        site = NewsletterSite.objects.create(
            site_slug=slug,
            name=name or slug.replace('_', ' ').title(),
            domain=domain,
            sender_name='Newsletter sender',
            sender_email='newsletter@example.com',
            double_opt_in=double_opt_in,
            home_url=f'http://{domain}/',
            privacy_url=f'http://{domain}/privacy/',
            email_header_text=f'{slug} saved header',
            is_active=True,
        )
        return site

    def make_campaign(self, site):
        return Campaign.objects.create(
            newsletter_site=site,
            subject='A useful update',
            html_content='<h2>Campaign heading</h2><p>Campaign content.</p>',
            text_content='Campaign heading\n\nCampaign content.',
        )

    def test_current_sites_resolve_explicit_named_namespaced_families(self):
        for slug in ('product_site', 'primary_site', 'secondary_site'):
            with self.subTest(site=slug):
                resolved = resolve_email_template(slug)
                self.assertFalse(resolved.uses_fallback)
                self.assertTrue(resolved.definition.name)
                self.assertTrue(all(getattr(resolved.definition, kind).count('/') >= 2 for kind in ('confirmation', 'campaign', 'preview')))

    def test_missing_site_registry_entry_uses_the_named_shared_fallback(self):
        resolved = resolve_email_template('future_newsletter_site')

        self.assertTrue(resolved.uses_fallback)
        self.assertEqual(resolved.definition.name, 'Shared Product newsletter email')
        self.assertEqual(get_email_template_identity('future_newsletter_site'), ('Shared Product newsletter email', True))

    def test_missing_site_registry_entry_renders_the_shared_fallback(self):
        site = self.make_site('future_newsletter_site', 'future.localhost')
        campaign = self.make_campaign(site)

        rendered = render_campaign_email(campaign)

        self.assertIn('showcase-email-frame', rendered['html_message'])
        self.assertNotIn('primary-email-frame', rendered['html_message'])

    @override_settings(
        NEWSLETTER_EMAIL_TEMPLATES={},
        NEWSLETTER_DEFAULT_EMAIL_TEMPLATE={
            'name': 'Broken shared fallback',
            'confirmation': 'newsletter/email/confirmation.html',
            'campaign': 'newsletter/email/does-not-exist.html',
            'preview': 'newsletter/email/preview.html',
        },
    )
    def test_invalid_shared_fallback_does_not_borrow_a_site_family(self):
        site = self.make_site('future_newsletter_site', 'future.localhost')
        campaign = self.make_campaign(site)

        with self.assertRaises(NewsletterEmailTemplateError):
            render_campaign_email(campaign)
        self.assertFalse(get_template_availability(site).available)

    @override_settings(
        NEWSLETTER_EMAIL_TEMPLATES={
            'primary_site': {
                'name': 'Broken site family',
                'confirmation': 'newsletter/email/does-not-exist.html',
                'campaign': 'newsletter/email/campaign.html',
                'preview': 'newsletter/email/preview.html',
            },
        },
    )
    def test_broken_explicit_family_does_not_fall_back(self):
        site = self.make_site('primary_site', 'localhost')

        with self.assertRaises(NewsletterEmailTemplateError) as raised:
            render_confirmation_email(site, Subscription(newsletter_site=site, email='person@example.com'))

        self.assertEqual(str(raised.exception), 'The newsletter email template is unavailable.')
        self.assertNotIn('does-not-exist', str(raised.exception))
        self.assertFalse(get_template_availability(site).available)

    @override_settings(
        NEWSLETTER_EMAIL_TEMPLATES={'primary_site': {}},
    )
    def test_incomplete_family_has_the_same_safe_error(self):
        with self.assertRaises(NewsletterEmailTemplateError) as raised:
            resolve_email_template('primary_site')

        self.assertEqual(str(raised.exception), 'The newsletter email template is unavailable.')

    def test_syntax_and_render_failures_have_the_same_safe_error(self):
        template_settings = deepcopy(settings.TEMPLATES)
        template_settings[0]['DIRS'] = [TEST_TEMPLATE_DIR, *template_settings[0]['DIRS']]
        invalid_mapping = {
            'name': 'Broken test family',
            'confirmation': 'newsletter/email/invalid_syntax.html',
            'campaign': 'newsletter/email/invalid_render.html',
            'preview': 'newsletter/email/invalid_render.html',
        }
        site = self.make_site('primary_site', 'localhost')
        with override_settings(NEWSLETTER_EMAIL_TEMPLATES={'primary_site': invalid_mapping}, TEMPLATES=template_settings):
            for message_kind in ('confirmation', 'campaign', 'preview'):
                with self.subTest(message_kind=message_kind), self.assertRaises(NewsletterEmailTemplateError) as raised:
                    render_email_template('primary_site', message_kind, {})
                self.assertEqual(str(raised.exception), 'The newsletter email template is unavailable.')
            self.assertFalse(get_template_availability(site).available)

    def test_two_sites_render_distinct_saved_branding_and_no_cross_site_markers(self):
        product_site = self.make_site('product_site', 'product.localhost')
        personal_site = self.make_site('primary_site', 'localhost')
        product_campaign = self.make_campaign(product_site)
        personal_campaign = self.make_campaign(personal_site)

        product_html = render_campaign_email(product_campaign)['html_message']
        personal_html = render_campaign_email(personal_campaign)['html_message']

        self.assertIn('showcase-email-frame', product_html)
        self.assertIn('product_site saved header', product_html)
        self.assertNotIn('primary-email-frame', product_html)
        self.assertIn('primary-email-frame', personal_html)
        self.assertIn('primary_site saved header', personal_html)
        self.assertNotIn('showcase-email-frame', personal_html)

    def test_product_email_uses_gradient_separators_with_solid_fallbacks(self):
        site = self.make_site('product_site', 'product.localhost')
        html = render_campaign_email(self.make_campaign(site))['html_message']

        self.assertEqual(html.count('background:linear-gradient(to right, transparent, #303238 20%, #303238 80%, transparent)'), 2)
        self.assertEqual(html.count('bgcolor="#303238"'), 2)

    def test_product_email_uses_centered_footer_links_and_places_unsubscribe_last(self):
        site = self.make_site('product_site', 'product.localhost')
        html = render_campaign_email(self.make_campaign(site), preview=True)['html_message']

        self.assertEqual(html.count('>Unsubscribe</a>'), 1)
        self.assertIn('Thank you for your support', html)
        self.assertIn('align="center" style="padding:24px 32px;background:#121314;color:#a6abb3;font-size:13px;line-height:1.5;text-align:center;"', html)
        self.assertEqual(html.count('display:inline-block;white-space:nowrap;'), 5)
        for label, href in (
            ('Features', 'https://product.example.com/en/features/'),
            ('Demo', 'https://demo.product.example.com'),
            ('Install', 'https://product.example.com/en/get-started/'),
            ('Support us', 'https://product.example.com/en/donate/'),
            ('product.example.com', 'https://product.example.com'),
            ('Privacy policy', 'https://product.example.com/en/legal/'),
        ):
            self.assertIn(f'href="{href}"', html)
            self.assertIn(f'>{label}</a>', html)
        self.assertIn('© Product Site', html)
        self.assertLess(html.index('>Support us</a>'), html.index('>Unsubscribe</a>'))
        self.assertLess(html.index('© Product Site'), html.index('>product.example.com</a>'))
        self.assertNotIn('>Website</a>', html)
        self.assertNotIn('saved footer', html)
        self.assertIn('color:#a6abb3;font-size:13px;font-weight:400;text-decoration:underline;text-decoration-color:#7f858e;', html)

    def test_campaign_families_render_one_mailtrap_unsubscribe_link(self):
        families = (
            ('product_site', 'product.localhost'),
            ('primary_site', 'localhost'),
            ('secondary_site', 'secondary.localhost'),
            ('future_newsletter_site', 'future.localhost'),
        )

        for slug, domain in families:
            with self.subTest(site=slug):
                site = self.make_site(slug, domain)
                rendered = render_campaign_email(self.make_campaign(site))
                html = rendered['html_message']
                text = rendered['message']

                self.assertEqual(html.count('>Unsubscribe</a>'), 1)
                self.assertEqual(html.count('href="__unsubscribe_url__"'), 1)
                self.assertNotIn('Unsubscribe:', text)
                self.assertNotIn('newsletter-unsubscribe', text)

    def test_preview_uses_synthetic_content_and_optional_brand_assets(self):
        site = self.make_site('secondary_site', 'secondary.localhost')
        site.email_logo_url = 'https://secondary.localhost/logo.png'
        site.email_logo_alt = 'Secondary Site logo'
        site.save(update_fields=['email_logo_url', 'email_logo_alt', 'updated_at'])

        rendered = render_template_preview(site)

        self.assertIn('Illustrative preview content.', rendered['html_message'])
        self.assertIn('Secondary Site logo', rendered['html_message'])
        self.assertIn('Example campaign content', rendered['html_message'])
        self.assertIn('newsletter-confirmation-preview', rendered['message'])
        self.assertNotIn('person@example.com', rendered['html_message'])
        self.assertNotIn('subscription', rendered['html_message'].lower())
        self.assertNotIn('person@example.com', rendered['message'])

    def test_snapshot_keeps_saved_branding_but_resolves_current_template(self):
        site = self.make_site('product_site', 'product.localhost')
        campaign = self.make_campaign(site)
        campaign.rendering_snapshot = build_rendering_snapshot(site, campaign)
        self.assertNotIn('email_accent_color', campaign.rendering_snapshot)
        campaign.rendering_snapshot['email_header_text'] = 'Snapshot header'
        campaign.rendering_snapshot['site_slug'] = 'product_site'
        mapping = deepcopy(settings.NEWSLETTER_EMAIL_TEMPLATES)
        mapping['product_site'] = mapping['primary_site']

        with override_settings(NEWSLETTER_EMAIL_TEMPLATES=mapping):
            rendered = render_campaign_email(campaign)

        self.assertIn('primary-email-frame', rendered['html_message'])
        self.assertIn('Snapshot header', rendered['html_message'])
        self.assertNotIn('showcase-email-frame', rendered['html_message'])
        self.assertNotIn('primary_site saved header', rendered['html_message'])

    def test_any_invalid_family_member_blocks_confirmation_without_persisting_email_state(self):
        site = self.make_site(double_opt_in=True)

        for broken_kind in ('confirmation', 'campaign', 'preview'):
            with self.subTest(broken_kind=broken_kind):
                mapping = deepcopy(settings.NEWSLETTER_EMAIL_TEMPLATES)
                mapping['product_site'][broken_kind] = 'newsletter/email/does-not-exist.html'
                with (
                    override_settings(NEWSLETTER_EMAIL_TEMPLATES=mapping),
                    self.assertRaises(NewsletterConfigurationError),
                ):
                    subscribe(site, 'person@example.com')

                self.assertEqual(Subscription.objects.count(), 0)
                self.assertEqual(Email.objects.count(), 0)

    def test_any_invalid_family_member_blocks_all_campaign_entry_points_with_exact_copy(self):
        site = self.make_site()
        campaign = self.make_campaign(site)
        future = timezone.now()
        Subscription.objects.create(
            newsletter_site=site,
            email='active@example.com',
            status=Subscription.Status.ACTIVE,
            activated_at=future,
        )

        for broken_kind in ('confirmation', 'campaign', 'preview'):
            with self.subTest(broken_kind=broken_kind):
                mapping = deepcopy(settings.NEWSLETTER_EMAIL_TEMPLATES)
                mapping['product_site'][broken_kind] = 'newsletter/email/does-not-exist.html'
                with override_settings(NEWSLETTER_EMAIL_TEMPLATES=mapping):
                    for action_name, action in (
                        ('preview', lambda: preview_campaign(campaign)),
                        ('test', lambda: queue_test_campaign(campaign, 'test@example.com')),
                        ('schedule', lambda: schedule_campaign(campaign, future + timedelta(hours=1))),
                        ('send', lambda: request_campaign_send(campaign)),
                    ):
                        with (
                            self.subTest(action=action_name),
                            self.assertRaisesMessage(
                                CampaignWorkflowError,
                                str(CAMPAIGN_TEMPLATE_UNAVAILABLE_ERROR),
                            ),
                        ):
                            action()

        self.assertEqual(Email.objects.count(), 0)
        self.assertEqual(CampaignDelivery.objects.count(), 0)

    def test_scheduled_campaign_returns_to_draft_when_template_breaks_before_start(self):
        site = self.make_site()
        subscriber = Subscription.objects.create(
            newsletter_site=site,
            email='active@example.com',
            status=Subscription.Status.ACTIVE,
            activated_at=timezone.now(),
        )
        campaign = self.make_campaign(site)
        campaign.status = Campaign.Status.SCHEDULED
        campaign.scheduled_for = timezone.now()
        campaign.save(update_fields=['status', 'scheduled_for', 'updated_at'])
        broken_mapping = deepcopy(settings.NEWSLETTER_EMAIL_TEMPLATES)
        broken_mapping['product_site'] = {
            'name': 'Broken Product family',
            'confirmation': 'newsletter/email/does-not-exist.html',
            'campaign': 'newsletter/email/campaign.html',
            'preview': 'newsletter/email/preview.html',
        }

        with override_settings(NEWSLETTER_EMAIL_TEMPLATES=broken_mapping):
            self.assertFalse(start_campaign(campaign))

        campaign.refresh_from_db()
        self.assertEqual(campaign.status, Campaign.Status.DRAFT)
        self.assertIn(str(CAMPAIGN_TEMPLATE_UNAVAILABLE_ERROR), campaign.last_error)
        self.assertEqual(campaign.deliveries.count(), 0)
        self.assertTrue(Subscription.objects.filter(pk=subscriber.pk).exists())

    def test_fresh_delivery_family_failure_has_safe_summary_and_no_post_office_row(self):
        site = self.make_site()
        Subscription.objects.create(
            newsletter_site=site,
            email='active@example.com',
            status=Subscription.Status.ACTIVE,
            activated_at=timezone.now(),
        )
        campaign = self.make_campaign(site)
        request_campaign_send(campaign)
        self.assertTrue(start_campaign(campaign))
        broken_mapping = deepcopy(settings.NEWSLETTER_EMAIL_TEMPLATES)
        broken_mapping['product_site'] = {
            'name': 'Broken Product family',
            'confirmation': 'newsletter/email/does-not-exist.html',
            'campaign': 'newsletter/email/campaign.html',
            'preview': 'newsletter/email/preview.html',
        }

        with override_settings(NEWSLETTER_EMAIL_TEMPLATES=broken_mapping):
            self.assertEqual(queue_pending_campaign_deliveries(), 0)

        delivery = CampaignDelivery.objects.get()
        self.assertEqual(delivery.status, CampaignDelivery.Status.FAILED)
        self.assertIsNone(delivery.post_office_email_id)
        self.assertEqual(delivery.last_error_summary, 'The newsletter email template is unavailable.')
        self.assertNotIn('active@example.com', delivery.last_error_summary)
        self.assertEqual(Email.objects.count(), 0)

    def test_retry_is_blocked_when_a_different_family_member_is_invalid(self):
        site = self.make_site()
        subscription = Subscription.objects.create(
            newsletter_site=site,
            email='active@example.com',
            status=Subscription.Status.ACTIVE,
            activated_at=timezone.now(),
        )
        campaign = self.make_campaign(site)
        campaign.status = Campaign.Status.COMPLETED_WITH_FAILURES
        campaign.rendering_snapshot = build_rendering_snapshot(site, campaign)
        campaign.save(update_fields=['status', 'rendering_snapshot', 'updated_at'])
        delivery = CampaignDelivery.objects.create(
            campaign=campaign,
            subscription=subscription,
            status=CampaignDelivery.Status.FAILED,
        )
        broken_mapping = deepcopy(settings.NEWSLETTER_EMAIL_TEMPLATES)
        broken_mapping['product_site']['confirmation'] = 'newsletter/email/does-not-exist.html'

        with (
            override_settings(NEWSLETTER_EMAIL_TEMPLATES=broken_mapping),
            self.assertRaisesMessage(CampaignWorkflowError, str(CAMPAIGN_TEMPLATE_UNAVAILABLE_ERROR)),
        ):
            retry_failed_deliveries(campaign)

        delivery.refresh_from_db()
        self.assertEqual(delivery.status, CampaignDelivery.Status.FAILED)
        self.assertIsNone(delivery.post_office_email_id)

    def test_readiness_is_site_scoped_for_template_failures(self):
        valid_site = self.make_site('primary_site', 'localhost')
        broken_site = self.make_site('product_site', 'product.localhost')
        mapping = deepcopy(settings.NEWSLETTER_EMAIL_TEMPLATES)
        mapping['product_site'] = {
            'name': 'Broken Product family',
            'confirmation': 'newsletter/email/does-not-exist.html',
            'campaign': 'newsletter/email/campaign.html',
            'preview': 'newsletter/email/preview.html',
        }

        with override_settings(NEWSLETTER_EMAIL_TEMPLATES=mapping):
            summary = get_dashboard_readiness_summary([valid_site, broken_site])

        self.assertEqual([(warning.site_id, warning.reasons) for warning in summary.warnings], [(broken_site.pk, ('email_template',))])


class NewsletterEmailTemplateAdminTests(TestCase):
    def setUp(self):
        self.site = NewsletterSite.objects.create(
            site_slug='product_site',
            name='Product Site',
            domain='product.localhost',
            sender_name='Product Site',
            sender_email='newsletter@example.com',
            home_url='http://product.localhost/',
            privacy_url='http://product.localhost/legal/',
            email_header_text='Saved Product header',
            is_active=True,
        )
        self.request_factory = RequestFactory()
        self.site_admin = NewsletterSiteAdmin(NewsletterSite, admin.site)

    def make_staff_user(self, username, *permission_codenames):
        user = get_user_model().objects.create_user(username=username, password='test-password', is_staff=True)
        user.is_verified = lambda: True
        permissions = Permission.objects.filter(content_type__app_label='newsletter', codename__in=permission_codenames)
        user.user_permissions.add(*permissions)
        return user

    def test_change_status_contains_identity_preview_action_and_no_selector(self):
        rendered = str(self.site_admin.email_template_status(self.site))

        self.assertIn('Current email template', str(self.site_admin.email_template_status.short_description))
        self.assertIn('Product Site newsletter email', rendered)
        self.assertIn('Preview email template', rendered)
        self.assertNotIn('select', rendered.lower())

    def test_change_page_places_template_status_with_saved_site_fields(self):
        request = self.request_factory.get('/admin/newsletter/newslettersite/change/')
        request.user = self.make_staff_user('site-change', 'view_newslettersite')

        response = self.site_admin.changeform_view(request, str(self.site.pk))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Current email template')
        self.assertContains(response, 'Product Site newsletter email')
        self.assertContains(response, 'Preview email template')

    def test_preview_is_private_saved_value_get_only_and_sandboxed(self):
        user = self.make_staff_user('site-preview', 'view_newslettersite')
        request = self.request_factory.get('/admin/newsletter/newslettersite/preview/')
        request.user = user

        response = self.site_admin.preview_email_template(request, self.site.pk)

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response['X-Robots-Tag'], 'noindex, nofollow, noarchive')
        self.assertEqual(response['Cache-Control'], 'private, no-store')
        self.assertContains(response, 'Email template preview: Product Site')
        self.assertEqual(response.content.decode().count('<h1'), 1)
        self.assertContains(response, 'HTML email preview')
        self.assertContains(response, 'Plain-text alternative')
        self.assertContains(response, 'sandbox=""', html=False)
        self.assertContains(response, 'srcdoc="&lt;!doctype html&gt;', html=False)
        self.assertContains(response, 'Saved Product header')
        self.assertNotContains(response, 'person@example.com')

        post = self.request_factory.post('/admin/newsletter/newslettersite/preview/')
        post.user = user
        self.assertEqual(self.site_admin.preview_email_template(post, self.site.pk).status_code, 405)

    def test_preview_requires_model_view_permission(self):
        request = self.request_factory.get('/admin/newsletter/newslettersite/preview/')
        request.user = self.make_staff_user('site-no-view')

        with self.assertRaises(PermissionDenied):
            self.site_admin.preview_email_template(request, self.site.pk)

    @override_settings(
        NEWSLETTER_EMAIL_TEMPLATES={
            'product_site': {
                'name': 'Broken Product family',
                'confirmation': 'newsletter/email/does-not-exist.html',
                'campaign': 'newsletter/email/campaign.html',
                'preview': 'newsletter/email/preview.html',
            },
        },
    )
    def test_invalid_preview_shows_warning_without_internal_details_or_substitute(self):
        request = self.request_factory.get('/admin/newsletter/newslettersite/preview/')
        request.user = self.make_staff_user('site-broken-view', 'view_newslettersite')

        response = self.site_admin.preview_email_template(request, self.site.pk)

        self.assertContains(response, 'Email template unavailable')
        self.assertContains(
            response,
            'Confirmation and campaign emails for this website are blocked until its email template is restored or corrected.',
        )
        self.assertNotContains(response, 'does-not-exist')
        self.assertNotContains(response, 'srcdoc=', html=False)
        self.assertNotContains(response, 'Shared Product newsletter email')
