from datetime import timedelta
from unittest import mock

from django.conf import settings
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.db import DatabaseError, connection
from django.test import RequestFactory, TestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from django_otp import DEVICE_ID_SESSION_KEY
from django_otp.plugins.otp_totp.models import TOTPDevice

from apps.newsletter.admin import CampaignAdmin, NewsletterSiteAdmin
from apps.newsletter.admin_views import (
    get_newsletter_attention_items,
    get_newsletter_dashboard_permissions,
)
from apps.newsletter.models import Campaign, CampaignDelivery, NewsletterSite, Subscription
from apps.newsletter.selectors import get_dashboard_visible_sites


@override_settings(
    DEBUG=True,
    NEWSLETTER_DELIVERY_ENABLED=True,
    NEWSLETTER_ALLOWED_FROM_ADDRESSES=['newsletter@example.com'],
)
class NewsletterDashboardTests(TestCase):
    def setUp(self):
        self.site = self.create_site()
        self.request_factory = RequestFactory()

    def create_site(self, *, slug='product_site', name='Product Site', is_active=True, sender_email='newsletter@example.com'):
        return NewsletterSite.objects.create(
            site_slug=slug,
            name=name,
            domain='product.localhost' if slug == 'product_site' else 'localhost',
            sender_name=name,
            sender_email=sender_email,
            home_url='http://product.localhost/' if slug == 'product_site' else 'http://localhost/',
            privacy_url='http://product.localhost/privacy/' if slug == 'product_site' else 'http://localhost/privacy/',
            email_header_text=name,
            is_active=is_active,
        )

    def make_staff_user(self, username, *permission_codenames):
        user = get_user_model().objects.create_user(
            username=username,
            password='test-password',
            is_staff=True,
        )
        permissions = Permission.objects.filter(
            content_type__app_label='newsletter',
            codename__in=permission_codenames,
        )
        user.user_permissions.add(*permissions)
        return user

    def verify_user(self, user):
        device = TOTPDevice.objects.create(user=user, name=f'device-{user.pk}', confirmed=True)
        self.client.force_login(user)
        session = self.client.session
        session[DEVICE_ID_SESSION_KEY] = device.persistent_id
        session.save()

    def dashboard_get(self, user, *, namespace='admin', query=None):
        self.verify_user(user)
        return self.client.get(
            reverse(f'{namespace}:newsletter_dashboard'),
            query or {},
            HTTP_HOST='dev-admin.localhost' if namespace == 'dev_admin' else 'admin.localhost',
        )

    def create_campaign(self, subject, *, site=None, status=Campaign.Status.DRAFT, target_count=None):
        return Campaign.objects.create(
            newsletter_site=site or self.site,
            subject=subject,
            html_content='<p>News</p>',
            text_content='News',
            status=status,
            target_count=target_count,
        )

    def test_dashboard_access_requires_newsletter_permission(self):
        user = self.make_staff_user('dashboard-no-permission')

        response = self.dashboard_get(user)

        self.assertEqual(response.status_code, 403)

    def test_each_newsletter_view_permission_opens_dashboard(self):
        permission_sets = (
            ('site', 'view_newslettersite'),
            ('subscriber', 'view_subscription'),
            ('campaign', 'view_campaign'),
            ('delivery', 'view_campaigndelivery'),
        )
        for label, permission in permission_sets:
            with self.subTest(permission=permission):
                user = self.make_staff_user(f'dashboard-{label}', permission)

                response = self.dashboard_get(user)

                self.assertEqual(response.status_code, 200)
                self.assertContains(response, 'Newsletter dashboard')
                self.assertContains(response, 'All websites')

    def test_add_only_user_gets_recovery_dashboard_without_site_data(self):
        user = self.make_staff_user('dashboard-add-only', 'add_newslettersite')

        response = self.dashboard_get(user)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'No newsletter data is available in your permitted scope.')
        self.assertContains(response, 'newsletter/newslettersite/add/')
        self.assertNotContains(response, 'Product Site')

    def test_dashboard_navigation_is_first_and_permission_aware(self):
        request = self.request_factory.get('/admin/')
        permitted_user = self.make_staff_user('dashboard-nav-permitted', 'view_campaign')
        request.user = permitted_user

        newsletter_app = next(app for app in admin.site.get_app_list(request) if app['app_label'] == 'newsletter')

        self.assertEqual(newsletter_app['models'][0]['name'], 'Dashboard')
        self.assertEqual(newsletter_app['models'][0]['add_url'], None)

        request.user = self.make_staff_user('dashboard-nav-hidden')
        newsletter_app = [app for app in admin.site.get_app_list(request) if app['app_label'] == 'newsletter']
        self.assertEqual(newsletter_app, [])

    def test_welcome_attention_items_are_compact_and_link_to_newsletter_dashboard(self):
        campaign = self.create_campaign('Failed campaign')
        CampaignDelivery.objects.create(campaign=campaign, status=CampaignDelivery.Status.FAILED)
        user = self.make_staff_user('welcome-newsletter-attention', 'view_campaigndelivery')
        self.verify_user(user)
        response = self.client.get(reverse('admin:index'), HTTP_HOST='admin.localhost')

        self.assertContains(response, '1 failed newsletter delivery')
        self.assertContains(response, '/admin/newsletter/dashboard/')

        request = self.request_factory.get('/admin/')
        request.user = user

        items = get_newsletter_attention_items(request, admin_site=admin.site)

        self.assertEqual(
            items,
            ({
                'label': '1 failed newsletter delivery',
                'url': '/admin/newsletter/dashboard/',
            },),
        )

    def test_welcome_attention_items_respect_newsletter_permissions(self):
        campaign = self.create_campaign('Failed campaign')
        CampaignDelivery.objects.create(campaign=campaign, status=CampaignDelivery.Status.FAILED)
        user = self.make_staff_user('welcome-newsletter-no-attention-permission')
        request = self.request_factory.get('/admin/')
        request.user = user

        self.assertEqual(get_newsletter_attention_items(request, admin_site=admin.site), ())

    def test_dashboard_uses_normal_and_dev_admin_namespaces(self):
        self.assertEqual(reverse('admin:newsletter_dashboard'), '/admin/newsletter/dashboard/')

        if not settings.ENABLE_DEV_ADMIN:
            return

        self.assertEqual(reverse('dev_admin:newsletter_dashboard'), '/dev-admin/newsletter/dashboard/')

        user = self.make_staff_user('dashboard-dev-admin', 'view_newslettersite')
        response = self.dashboard_get(user, namespace='dev_admin')

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, '/dev-admin/newsletter/newslettersite/')

    def test_subscriber_summary_is_scoped_and_does_not_render_email_addresses(self):
        other_site = self.create_site(slug='primary_site', name='Primary site')
        Subscription.objects.create(newsletter_site=self.site, email='active-only@example.com', status=Subscription.Status.ACTIVE)
        Subscription.objects.create(newsletter_site=self.site, email='pending-only@example.com', status=Subscription.Status.PENDING)
        Subscription.objects.create(newsletter_site=other_site, email='other-site@example.com', status=Subscription.Status.UNSUBSCRIBED)
        user = self.make_staff_user('dashboard-subscriber', 'view_subscription')

        all_response = self.dashboard_get(user)
        all_summary = all_response.context['subscribers']['summary']
        self.assertEqual(all_summary['active_count'], 1)
        self.assertEqual(all_summary['pending_count'], 1)
        self.assertEqual(all_summary['unsubscribed_count'], 1)
        self.assertEqual(all_summary['total_count'], 3)
        self.assertEqual({row['site_name'] for row in all_summary['site_rows']}, {'Product Site', 'Primary site'})
        self.assertNotContains(all_response, 'active-only@example.com')
        self.assertNotContains(all_response, 'other-site@example.com')
        self.assertContains(all_response, 'newsletter_site__id__exact=', html=False)
        self.assertContains(
            all_response,
            'aria-labelledby="newsletter-dashboard-subscriber-active-label newsletter-dashboard-subscriber-active-count"',
        )
        self.assertContains(
            all_response,
            (
                f'aria-labelledby="newsletter-dashboard-subscriber-site-{self.site.pk}-title '
                f'newsletter-dashboard-subscriber-site-{self.site.pk}-active-label '
                f'newsletter-dashboard-subscriber-site-{self.site.pk}-active-count"'
            ),
        )

        selected_response = self.dashboard_get(user, query={'site': self.site.pk})
        selected_summary = selected_response.context['subscribers']['summary']
        self.assertEqual(selected_summary['total_count'], 2)
        self.assertEqual(selected_summary['site_rows'], ())
        self.assertContains(selected_response, 'Current website scope')
        self.assertContains(selected_response, 'Product Site')

    def test_subscriber_summary_counts_multiple_subscriptions_per_status(self):
        for index in range(3):
            Subscription.objects.create(
                newsletter_site=self.site,
                email=f'active-{index}@example.com',
                status=Subscription.Status.ACTIVE,
            )
        for index in range(4):
            Subscription.objects.create(
                newsletter_site=self.site,
                email=f'pending-{index}@example.com',
                status=Subscription.Status.PENDING,
            )
        user = self.make_staff_user('dashboard-multiple-subscribers', 'view_subscription')

        response = self.dashboard_get(user)

        summary = response.context['subscribers']['summary']
        self.assertEqual(summary['active_count'], 3)
        self.assertEqual(summary['pending_count'], 4)
        self.assertEqual(summary['total_count'], 7)

    def test_derived_visible_site_lookup_selects_distinct_site_rows(self):
        Subscription.objects.create(
            newsletter_site=self.site,
            email='first@example.com',
            status=Subscription.Status.ACTIVE,
        )
        Subscription.objects.create(
            newsletter_site=self.site,
            email='second@example.com',
            status=Subscription.Status.PENDING,
        )
        user = self.make_staff_user('dashboard-distinct-sites', 'view_subscription')
        request = self.request_factory.get('/admin/newsletter/dashboard/')
        request.user = user
        permissions = get_newsletter_dashboard_permissions(request, admin_site=admin.site)

        with CaptureQueriesContext(connection) as captured_queries:
            visible_sites = get_dashboard_visible_sites(request, admin.site, permissions)

        self.assertEqual([(site.pk, site.name) for site in visible_sites], [(self.site.pk, self.site.name)])
        site_queries = [
            query['sql']
            for query in captured_queries
            if 'newsletter_subscription' in query['sql']
            and 'newsletter_newslettersite' in query['sql']
        ]
        self.assertEqual(len(site_queries), 1)
        self.assertIn('SELECT DISTINCT', site_queries[0].upper())

    def test_all_sites_subscriber_breakdown_includes_visible_zero_count_site(self):
        other_site = self.create_site(slug='primary_site', name='Primary site')
        Subscription.objects.create(newsletter_site=self.site, email='one@example.com', status=Subscription.Status.ACTIVE)
        user = self.make_staff_user('dashboard-zero-site', 'view_newslettersite', 'view_subscription')

        response = self.dashboard_get(user)

        rows = response.context['subscribers']['summary']['site_rows']
        zero_row = next(row for row in rows if row['site_name'] == other_site.name)
        self.assertEqual(zero_row['total_count'], 0)

    def test_invalid_filter_falls_back_without_echoing_raw_value(self):
        user = self.make_staff_user('dashboard-invalid-filter', 'view_newslettersite')
        raw_value = 'not-a-valid-site'

        response = self.dashboard_get(user, query={'site': raw_value})

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'This website is no longer available in your permitted newsletter scope.')
        self.assertNotContains(response, raw_value)
        self.assertEqual(response.context['current_scope'], 'All websites')

    def test_selected_site_is_applied_to_campaigns_and_delivery_attention(self):
        other_site = self.create_site(slug='primary_site', name='Primary site')
        selected_campaign = self.create_campaign('Selected campaign', target_count=4)
        other_campaign = self.create_campaign('Other campaign', site=other_site, target_count=9)
        CampaignDelivery.objects.create(campaign=selected_campaign, status=CampaignDelivery.Status.FAILED)
        CampaignDelivery.objects.create(campaign=other_campaign, status=CampaignDelivery.Status.FAILED)
        user = self.make_staff_user(
            'dashboard-selected-scope',
            'view_newslettersite',
            'view_campaign',
            'view_campaigndelivery',
        )

        response = self.dashboard_get(user, query={'site': self.site.pk})

        self.assertEqual([row['subject'] for row in response.context['campaigns']['rows']], ['Selected campaign'])
        self.assertEqual(response.context['deliveries']['summary']['failed_count'], 1)
        self.assertContains(response, 'Selected campaign')
        self.assertNotContains(response, 'Other campaign')

    def test_recent_campaigns_are_ordered_and_unknown_status_is_readable(self):
        older = self.create_campaign('Older campaign', target_count=None)
        newer = self.create_campaign('Newer campaign', status='unsupported_status')
        Campaign.objects.filter(pk=older.pk).update(updated_at=timezone.now() - timedelta(days=1))
        Campaign.objects.filter(pk=newer.pk).update(updated_at=timezone.now())
        user = self.make_staff_user('dashboard-campaigns', 'view_campaign')

        response = self.dashboard_get(user)

        rows = response.context['campaigns']['rows']
        self.assertEqual([row['subject'] for row in rows], ['Newer campaign', 'Older campaign'])
        self.assertEqual(rows[0]['status'], 'Unsupported status')
        self.assertIsNone(rows[1]['target_count'])
        self.assertNotContains(response, 'Newsletter dashboard is temporarily unavailable')

    def test_campaign_delivery_links_are_gated_by_delivery_permission(self):
        campaign = self.create_campaign('Campaign with history')
        CampaignDelivery.objects.create(campaign=campaign, status=CampaignDelivery.Status.SENT)
        campaign_viewer = self.make_staff_user('dashboard-campaign-link', 'view_campaign')

        response = self.dashboard_get(campaign_viewer)

        self.assertEqual(response.context['campaigns']['rows'][0]['delivery_url'], None)
        delivery_viewer = self.make_staff_user('dashboard-delivery-link', 'view_campaign', 'view_campaigndelivery')
        response = self.dashboard_get(delivery_viewer)
        self.assertIn('campaign__id__exact=', response.context['campaigns']['rows'][0]['delivery_url'])

    def test_delivery_attention_separates_queued_and_failed_and_excludes_skipped(self):
        queued_campaign = self.create_campaign('Queued campaign')
        failed_campaign = self.create_campaign('Failed campaign')
        skipped_campaign = self.create_campaign('Skipped campaign')
        CampaignDelivery.objects.create(campaign=queued_campaign, status=CampaignDelivery.Status.QUEUED)
        CampaignDelivery.objects.create(campaign=failed_campaign, status=CampaignDelivery.Status.FAILED)
        CampaignDelivery.objects.create(campaign=skipped_campaign, status=CampaignDelivery.Status.SKIPPED_UNSUBSCRIBED)
        user = self.make_staff_user('dashboard-delivery-attention', 'view_campaigndelivery')

        response = self.dashboard_get(user)

        summary = response.context['deliveries']['summary']
        self.assertEqual(summary['total_count'], 3)
        self.assertEqual(summary['queued_count'], 1)
        self.assertEqual(summary['failed_count'], 1)
        self.assertEqual({row['subject'] for row in summary['campaign_rows']}, {'Queued campaign', 'Failed campaign'})
        self.assertNotContains(response, 'No queued or failed deliveries require attention.')

    def test_delivery_history_without_attention_has_distinct_empty_message(self):
        campaign = self.create_campaign('Sent campaign')
        CampaignDelivery.objects.create(campaign=campaign, status=CampaignDelivery.Status.SENT)
        user = self.make_staff_user('dashboard-no-delivery-attention', 'view_campaigndelivery')

        response = self.dashboard_get(user)

        self.assertContains(response, 'No queued or failed deliveries require attention.')
        self.assertNotContains(response, 'No delivery history is available yet.')

    def test_readiness_reports_inactive_invalid_and_ready_sites(self):
        inactive_site = self.create_site(slug='primary_site', name='Inactive site', is_active=False)
        invalid_site = self.create_site(slug='secondary_site', name='Invalid site', is_active=True, sender_email='wrong@example.com')
        invalid_site.domain = 'secondary.localhost'
        invalid_site.home_url = 'http://secondary.localhost/'
        invalid_site.privacy_url = 'http://secondary.localhost/privacy/'
        invalid_site.save()
        user = self.make_staff_user('dashboard-readiness', 'view_newslettersite')

        response = self.dashboard_get(user)

        warnings = response.context['readiness']['summary']['warnings']
        self.assertEqual({warning['site_name'] for warning in warnings}, {'Inactive site', 'Invalid site'})
        self.assertContains(response, 'This newsletter website is inactive.')
        self.assertContains(response, 'Sender configuration is incomplete.')
        self.assertNotContains(response, 'All selected newsletter websites are ready.')
        self.assertNotIn('Product Site', {warning['site_name'] for warning in warnings})
        self.assertTrue(NewsletterSite.objects.filter(pk=inactive_site.pk).exists())

    def test_selected_site_is_applied_to_readiness(self):
        self.create_site(slug='primary_site', name='Inactive site', is_active=False)
        user = self.make_staff_user('dashboard-selected-readiness', 'view_newslettersite')

        response = self.dashboard_get(user, query={'site': self.site.pk})

        self.assertEqual(response.context['readiness']['summary']['warnings'], ())
        self.assertTrue(response.context['readiness']['summary']['ready'])
        self.assertContains(response, 'All selected newsletter websites are ready.')
        self.assertNotContains(response, 'This newsletter website is inactive.')

    @override_settings(NEWSLETTER_DELIVERY_ENABLED=False)
    def test_readiness_reports_global_delivery_disabled_without_claiming_ready(self):
        user = self.make_staff_user('dashboard-delivery-disabled', 'view_newslettersite')

        response = self.dashboard_get(user)

        self.assertContains(response, 'Newsletter delivery is disabled in the current configuration.')
        self.assertFalse(response.context['readiness']['summary']['ready'])
        self.assertNotContains(response, 'All selected newsletter websites are ready.')

    @mock.patch('apps.newsletter.admin_views.get_dashboard_subscriber_summary', side_effect=DatabaseError)
    def test_optional_section_database_failure_keeps_dashboard_usable(self, _summary):
        campaign = self.create_campaign('Still visible campaign')
        user = self.make_staff_user('dashboard-partial-failure', 'view_subscription', 'view_campaign')

        response = self.dashboard_get(user)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'This summary is temporarily unavailable.')
        self.assertContains(response, campaign.subject)

    @mock.patch('apps.newsletter.admin_views.get_dashboard_visible_sites', side_effect=DatabaseError)
    def test_visible_site_failure_returns_complete_unavailable_dashboard(self, _visible_sites):
        user = self.make_staff_user('dashboard-complete-failure', 'view_newslettersite')

        response = self.dashboard_get(user)

        self.assertContains(response, 'The newsletter dashboard is temporarily unavailable.', status_code=503)

    def test_dashboard_is_non_cacheable_and_not_indexable(self):
        user = self.make_staff_user('dashboard-headers', 'view_newslettersite')

        response = self.dashboard_get(user)

        self.assertEqual(response['X-Robots-Tag'], 'noindex, nofollow, noarchive')
        self.assertIn('no-cache', response['Cache-Control'])
        self.assertContains(response, '<meta name="robots" content="noindex, nofollow, noarchive">', html=True)

    def test_scope_hooks_are_used_by_existing_newsletter_admins(self):
        request = self.request_factory.get('/admin/newsletter/')
        request.user = self.make_staff_user('dashboard-scope-hooks', 'view_campaign', 'view_campaigndelivery')

        self.assertIsInstance(admin.site._registry[NewsletterSite], NewsletterSiteAdmin)
        self.assertIsInstance(admin.site._registry[Campaign], CampaignAdmin)
        campaign_queryset = admin.site._registry[Campaign].get_queryset(request)
        delivery_queryset = admin.site._registry[CampaignDelivery].get_queryset(request)

        self.assertEqual(campaign_queryset.model, Campaign)
        self.assertEqual(delivery_queryset.model, CampaignDelivery)
