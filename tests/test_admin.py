from datetime import timedelta

from django import forms
from django.contrib import admin
from django.contrib.admin.helpers import AdminForm
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.messages.storage.fallback import FallbackStorage
from django.core.exceptions import PermissionDenied
from django.forms import Select
from django.http import Http404
from django.template.loader import render_to_string
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django_otp import DEVICE_ID_SESSION_KEY
from django_otp.plugins.otp_totp.models import TOTPDevice
from post_office.models import Email

from apps.newsletter.admin import (
    CampaignAdmin,
    CampaignDeliveryAdmin,
    NewsletterSiteAdmin,
    SubscriptionAdmin,
)
from apps.newsletter.models import (
    Campaign,
    CampaignDelivery,
    NewsletterSite,
    Subscription,
)


class SubscriptionFieldsetContractForm(forms.Form):
    ordinary = forms.CharField(label='Ordinary field', help_text='Ordinary help text.')
    checkbox = forms.BooleanField(label='Enable option', required=False, help_text='Checkbox help text.')
    hidden = forms.CharField(widget=forms.HiddenInput, initial='hidden value')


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
class NewsletterAdminTests(TestCase):
    def setUp(self):
        self.site = NewsletterSite.objects.create(
            site_slug='product_site',
            name='Product Site',
            domain='product.localhost',
            sender_name='Product Site',
            sender_email='newsletter@example.com',
            home_url='http://product.localhost/',
            privacy_url='http://product.localhost/legal/',
            email_header_text='Product Site',
            is_active=True,
        )
        self.model_admin = SubscriptionAdmin(Subscription, admin.site)
        self.site_admin = NewsletterSiteAdmin(NewsletterSite, admin.site)
        self.campaign_admin = CampaignAdmin(Campaign, admin.site)
        self.delivery_admin = CampaignDeliveryAdmin(CampaignDelivery, admin.site)
        self.request_factory = RequestFactory()

    def test_newsletter_site_admin_form_uses_website_dropdown_for_site_slug(self):
        from apps.newsletter.forms import NewsletterSiteAdminForm

        form = NewsletterSiteAdminForm()

        self.assertIsInstance(form.fields['site_slug'].widget, Select)
        self.assertEqual(form.fields['site_slug'].label, 'Website')
        self.assertIn(('primary_site', 'Primary Site'), form.fields['site_slug'].choices)
        self.assertIn(('secondary_site', 'Secondary Site'), form.fields['site_slug'].choices)
        self.assertIn(('product_site', 'Product Site'), form.fields['site_slug'].choices)

    def test_newsletter_site_admin_hides_template_owned_footer_settings(self):
        from apps.newsletter.forms import NewsletterSiteAdminForm

        form = NewsletterSiteAdminForm(instance=self.site)

        self.assertNotIn('email_footer_text', form.fields)
        self.assertNotIn('email_accent_color', form.fields)
        self.assertNotIn('footer_links', self.site_admin.inlines)

    def test_newsletter_site_admin_add_form_validates_without_footer_settings(self):
        from apps.newsletter.forms import NewsletterSiteAdminForm

        form = NewsletterSiteAdminForm(data={
            'site_slug': 'primary_site',
            'name': 'New Primary Site',
            'domain': 'localhost',
            'sender_name': 'Primary Site',
            'sender_email': 'newsletter@example.com',
            'reply_to_email': '',
            'is_active': '',
            'double_opt_in': 'on',
            'public_heading': 'Stay up to date',
            'public_description': '',
            'confirmation_success_message': '',
            'home_url': 'http://localhost/',
            'privacy_url': 'http://localhost/privacy/',
            'email_header_text': 'Primary Site',
            'email_logo_url': '',
            'email_logo_alt': '',
        })

        self.assertTrue(form.is_valid(), form.errors)

    def test_campaign_change_places_featured_image_preview_after_upload(self):
        campaign = Campaign.objects.create(
            newsletter_site=self.site,
            subject='Image placement',
            html_content='<p>News</p>',
            text_content='News',
        )
        request = self.request_factory.get(f'/admin/newsletter/campaign/{campaign.pk}/change/')

        fields = self.campaign_admin.get_fieldsets(request, campaign)[0][1]['fields']

        self.assertLess(fields.index('featured_image_upload'), fields.index('featured_image_preview'))
        self.assertEqual(fields[fields.index('featured_image_upload'):fields.index('featured_image_upload') + 2], (
            'featured_image_upload',
            'featured_image_preview',
        ))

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

    def test_admin_add_uses_subscribe_outcome_subscription(self):
        request = self.request_factory.post('/admin/newsletter/subscription/add/')
        obj = Subscription(
            newsletter_site=self.site,
            email='person@example.com',
        )

        self.model_admin.save_model(request, obj, form=None, change=False)

        self.assertIsNotNone(obj.pk)
        self.assertFalse(obj._state.adding)
        self.assertEqual(obj.source, Subscription.Source.ADMIN)
        self.assertEqual(
            Subscription.objects.get(pk=obj.pk).source,
            Subscription.Source.ADMIN,
        )

    def test_subscription_changelist_has_bulk_unsubscribe_action(self):
        request = self.request_factory.get('/admin/newsletter/subscription/')
        request.user = self.make_staff_user('subscription-admin', 'view_subscription', 'change_subscription')

        actions = self.model_admin.get_actions(request)

        self.assertIn('unsubscribe_selected', actions)
        self.assertNotIn('delete_selected', actions)

    def test_subscription_changelist_has_service_backed_bulk_delete_action_for_delete_users(self):
        request = self.request_factory.get('/admin/newsletter/subscription/')
        request.user = self.make_staff_user('subscription-delete-admin', 'view_subscription', 'delete_subscription')

        actions = self.model_admin.get_actions(request)

        self.assertIn('delete_selected', actions)

    def test_subscription_delete_model_removes_linked_raw_data(self):
        subscription = Subscription.objects.create(
            newsletter_site=self.site,
            email='person@example.com',
        )
        request = self.request_factory.post(
            f'/admin/newsletter/subscription/{subscription.pk}/delete/',
        )
        request.user = self.make_staff_user('subscription-delete-user', 'delete_subscription')

        self.assertTrue(self.model_admin.has_delete_permission(request, subscription))
        self.model_admin.delete_model(request, subscription)

        self.assertFalse(Subscription.objects.filter(pk=subscription.pk).exists())

    def test_bulk_subscription_delete_uses_privacy_service(self):
        subscription = Subscription.objects.create(
            newsletter_site=self.site,
            email='person@example.com',
        )
        request = self.request_factory.post(
            '/admin/newsletter/subscription/',
            {'post': 'yes'},
        )
        request.user = self.make_staff_user('bulk-subscription-delete-user', 'delete_subscription')
        request.session = {}
        request._messages = FallbackStorage(request)

        self.model_admin.delete_selected(
            request,
            Subscription.objects.filter(pk=subscription.pk),
        )

        self.assertFalse(Subscription.objects.filter(pk=subscription.pk).exists())

    def test_change_form_delete_and_changelist_bulk_delete_use_the_privacy_service(self):
        subscription = Subscription.objects.create(
            newsletter_site=self.site,
            email='person@example.com',
        )
        user = get_user_model().objects.create_superuser(
            username='subscription-superuser',
            password='test-password',
        )
        device = TOTPDevice.objects.create(user=user, name='default', confirmed=True)
        self.client.force_login(user)
        session = self.client.session
        session[DEVICE_ID_SESSION_KEY] = device.persistent_id
        session.save()

        change_response = self.client.get(
            reverse('admin:newsletter_subscription_change', args=[subscription.pk]),
            HTTP_HOST='admin.localhost',
        )
        changelist_response = self.client.get(
            reverse('admin:newsletter_subscription_changelist'),
            HTTP_HOST='admin.localhost',
        )
        resend_response = self.client.post(
            reverse('admin:newsletter_subscription_send_confirmation', args=[subscription.pk]),
            HTTP_HOST='admin.localhost',
        )

        self.assertContains(change_response, 'class="deletelink">Delete</a>', html=False)
        self.assertContains(change_response, 'Send email')
        self.assertContains(changelist_response, 'Delete selected subscriptions')
        self.assertEqual(resend_response.status_code, 302)
        self.assertEqual(subscription.confirmation_emails.count(), 1)

        delete_response = self.client.post(
            reverse('admin:newsletter_subscription_delete', args=[subscription.pk]),
            {'post': 'yes'},
            HTTP_HOST='admin.localhost',
        )

        self.assertEqual(delete_response.status_code, 302)
        self.assertFalse(Subscription.objects.filter(pk=subscription.pk).exists())

    def test_subscription_fieldset_follows_django_61_accessibility_contract(self):
        form = SubscriptionFieldsetContractForm(data={'checkbox': 'on', 'hidden': 'hidden value'})
        self.assertFalse(form.is_valid())
        admin_form = AdminForm(
            form,
            ((None, {'fields': (('ordinary', 'checkbox'), 'hidden')}),),
            {},
        )

        rendered = render_to_string(
            'admin/newsletter/subscription/fieldset.html',
            {
                'fieldset': next(iter(admin_form)),
                'heading_level': 2,
                'prefix': 'fieldset',
                'id_prefix': 0,
                'id_suffix': 0,
                'original': None,
                'has_change_permission': False,
            },
        )

        label_position = rendered.index('for="id_ordinary"')
        help_position = rendered.index('id="id_ordinary_helptext"')
        error_position = rendered.index('id="id_ordinary_error"')
        input_position = rendered.index('id="id_ordinary"')
        self.assertLess(label_position, help_position)
        self.assertLess(help_position, error_position)
        self.assertLess(error_position, input_position)
        self.assertIn('aria-describedby="id_ordinary_helptext id_ordinary_error"', rendered)
        self.assertIn('required', rendered[input_position:])
        self.assertIn('<div class="checkbox">', rendered)
        self.assertIn('for="id_checkbox">Enable option</label>', rendered)
        self.assertIn('class="form-row hidden field-hidden"', rendered)
        self.assertIn('type="hidden" name="hidden"', rendered)

    def test_subscription_change_form_preserves_pending_send_email_control(self):
        subscription = Subscription.objects.create(
            newsletter_site=self.site,
            email='pending-markup@example.com',
        )
        user = get_user_model().objects.create_superuser(
            username='subscription-markup-superuser',
            password='test-password',
        )
        device = TOTPDevice.objects.create(user=user, name='default', confirmed=True)
        self.client.force_login(user)
        session = self.client.session
        session[DEVICE_ID_SESSION_KEY] = device.persistent_id
        session.save()

        response = self.client.get(
            reverse('admin:newsletter_subscription_change', args=[subscription.pk]),
            HTTP_HOST='admin.localhost',
        )

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Send email')
        self.assertContains(
            response,
            f'formaction="{reverse("admin:newsletter_subscription_send_confirmation", args=[subscription.pk])}"',
            html=False,
        )
        self.assertContains(response, 'formmethod="post"', html=False)

    def test_newsletter_site_changelist_has_bulk_activation_action(self):
        request = self.request_factory.get('/admin/newsletter/newslettersite/')
        request.user = self.make_staff_user('site-admin', 'view_newslettersite', 'change_newslettersite')

        actions = self.site_admin.get_actions(request)

        self.assertIn('activate_selected', actions)

        inactive_site = NewsletterSite.objects.create(
            site_slug='inactive',
            name='Inactive site',
            domain='inactive.localhost',
            sender_name='Inactive site',
            sender_email='newsletter@example.com',
            home_url='http://inactive.localhost/',
            privacy_url='http://inactive.localhost/legal/',
            email_header_text='Inactive site',
            is_active=False,
        )
        request = self.request_factory.post('/admin/newsletter/newslettersite/')
        request.user = self.make_staff_user('site-action-admin', 'view_newslettersite', 'change_newslettersite')
        request.session = {}
        request._messages = FallbackStorage(request)

        self.site_admin.activate_selected(request, NewsletterSite.objects.filter(pk=inactive_site.pk))

        inactive_site.refresh_from_db()
        self.assertTrue(inactive_site.is_active)

    def test_change_permission_does_not_authorize_privacy_deletion(self):
        subscription = Subscription.objects.create(
            newsletter_site=self.site,
            email='person@example.com',
        )
        request = self.request_factory.post(
            f'/admin/newsletter/subscription/{subscription.pk}/privacy-delete/',
        )
        request.user = self.make_staff_user(
            'change-only',
            'view_subscription',
            'change_subscription',
        )

        with self.assertRaises(PermissionDenied):
            self.model_admin.privacy_delete_subscription(request, subscription.pk)

        self.assertTrue(Subscription.objects.filter(pk=subscription.pk).exists())

    def test_delete_and_view_permissions_authorize_privacy_deletion(self):
        subscription = Subscription.objects.create(
            newsletter_site=self.site,
            email='person@example.com',
        )
        request = self.request_factory.post(
            f'/admin/newsletter/subscription/{subscription.pk}/privacy-delete/',
        )
        request.user = self.make_staff_user(
            'privacy-delete',
            'view_subscription',
            'delete_subscription',
        )
        request.session = {}
        request._messages = FallbackStorage(request)

        response = self.model_admin.privacy_delete_subscription(
            request,
            subscription.pk,
        )

        self.assertEqual(response.status_code, 302)
        self.assertFalse(Subscription.objects.filter(pk=subscription.pk).exists())

    def test_privacy_delete_get_only_renders_confirmation(self):
        subscription = Subscription.objects.create(
            newsletter_site=self.site,
            email='person@example.com',
        )
        request = self.request_factory.get(
            f'/admin/newsletter/subscription/{subscription.pk}/privacy-delete/',
        )
        request.user = self.make_staff_user(
            'privacy-confirmation',
            'view_subscription',
            'delete_subscription',
        )
        request.user.is_verified = lambda: True

        response = self.model_admin.privacy_delete_subscription(
            request,
            subscription.pk,
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(Subscription.objects.filter(pk=subscription.pk).exists())

    def test_view_only_permission_cannot_open_campaign_send_action(self):
        campaign = Campaign.objects.create(
            newsletter_site=self.site,
            subject='A useful update',
            html_content='<p>News</p>',
            text_content='News',
        )
        request = self.request_factory.get(
            f'/admin/newsletter/campaign/{campaign.pk}/send/',
        )
        request.user = self.make_staff_user(
            'campaign-view-only',
            'view_campaign',
        )

        with self.assertRaises(PermissionDenied):
            self.campaign_admin.send(request, campaign.pk)

        campaign.refresh_from_db()
        self.assertEqual(campaign.status, Campaign.Status.DRAFT)

    def test_campaign_changelist_has_bulk_cancel_action(self):
        request = self.request_factory.get('/admin/newsletter/campaign/')
        request.user = self.make_staff_user('campaign-admin', 'view_campaign', 'change_campaign')

        self.assertIn('cancel_selected_scheduled', self.campaign_admin.get_actions(request))

    def test_campaign_changelist_omits_delivery_count_columns(self):
        request = self.request_factory.get('/admin/newsletter/campaign/')
        request.user = self.make_staff_user('campaign-list-columns', 'view_campaign')

        self.assertEqual(
            self.campaign_admin.get_list_display(request),
            ('subject', 'newsletter_site', 'status', 'scheduled_for', 'updated_at'),
        )

    def test_campaign_changelist_has_native_newsletter_site_filter(self):
        Campaign.objects.create(
            newsletter_site=self.site,
            subject='Filterable campaign',
            html_content='<p>News</p>',
            text_content='News',
        )
        request = self.request_factory.get('/admin/newsletter/campaign/')
        request.user = self.make_staff_user('campaign-site-filter', 'view_campaign')
        request.user.is_verified = lambda: True

        response = self.campaign_admin.changelist_view(request)
        response.render()

        filter_specs = response.context_data['cl'].filter_specs
        newsletter_site_filter = next(
            spec for spec in filter_specs if str(spec.title) == 'Newsletter site'
        )
        self.assertIn((self.site.pk, self.site.name), newsletter_site_filter.lookup_choices)

    def test_campaign_delivery_changelist_has_bulk_retry_action_for_campaign_managers(self):
        request = self.request_factory.get('/admin/newsletter/campaigndelivery/')
        request.user = self.make_staff_user('delivery-admin', 'view_campaigndelivery', 'change_campaign')

        self.assertIn('retry_selected_failed', self.delivery_admin.get_actions(request))

    def test_campaign_delivery_root_lists_only_campaigns_with_deliveries(self):
        subscription = Subscription.objects.create(
            newsletter_site=self.site,
            email='person@example.com',
        )
        campaign_with_delivery = Campaign.objects.create(
            newsletter_site=self.site,
            subject='Campaign with delivery',
            html_content='<p>News</p>',
            text_content='News',
        )
        CampaignDelivery.objects.create(
            campaign=campaign_with_delivery,
            subscription=subscription,
        )
        Campaign.objects.create(
            newsletter_site=self.site,
            subject='Empty draft campaign',
            html_content='<p>Draft</p>',
            text_content='Draft',
        )
        request = self.request_factory.get('/admin/newsletter/campaigndelivery/')
        request.user = self.make_staff_user('delivery-selector', 'view_campaigndelivery')
        request.user.is_verified = lambda: True

        response = self.delivery_admin.changelist_view(request)
        response.render()

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Select a campaign')
        self.assertContains(response, 'Campaign with delivery')
        self.assertNotContains(response, 'Empty draft campaign')
        self.assertNotContains(response, 'person@example.com')
        self.assertContains(
            response,
            f'?campaign__id__exact={campaign_with_delivery.pk}',
        )
        self.assertContains(response, 'id="changelist-search"')
        self.assertContains(response, 'class="sortable column-campaign_subject"')
        filter_specs = response.context_data['cl'].filter_specs
        newsletter_site_filter = next(
            spec for spec in filter_specs if str(spec.title) == 'Newsletter site'
        )
        self.assertIn((self.site.pk, self.site.name), newsletter_site_filter.lookup_choices)

    def test_campaign_delivery_selector_supports_search_and_pagination(self):
        subscription = Subscription.objects.create(
            newsletter_site=self.site,
            email='person@example.com',
        )
        first_campaign = Campaign.objects.create(
            newsletter_site=self.site,
            subject='First campaign',
            html_content='<p>First</p>',
            text_content='First',
        )
        second_campaign = Campaign.objects.create(
            newsletter_site=self.site,
            subject='Second campaign',
            html_content='<p>Second</p>',
            text_content='Second',
        )
        CampaignDelivery.objects.create(campaign=first_campaign, subscription=subscription)
        CampaignDelivery.objects.create(campaign=second_campaign, subscription=subscription)
        self.delivery_admin.list_per_page = 1
        request = self.request_factory.get(
            '/admin/newsletter/campaigndelivery/',
            {'q': 'campaign', 'p': '2'},
        )
        request.user = self.make_staff_user('delivery-selector-page', 'view_campaigndelivery')
        request.user.is_verified = lambda: True

        response = self.delivery_admin.changelist_view(request)
        response.render()

        self.assertEqual(response.context_data['cl'].page_num, 2)
        self.assertContains(response, 'First campaign')
        self.assertNotContains(response, 'Second campaign')
        self.assertEqual(response.context_data['cl'].paginator.count, 2)
        self.assertEqual(len(response.context_data['cl'].result_list), 1)
        self.assertEqual(response.context_data['cl'].result_list[0].campaign_id, first_campaign.pk)

    def test_campaign_delivery_selector_supports_sorting(self):
        subscription = Subscription.objects.create(
            newsletter_site=self.site,
            email='person@example.com',
        )
        alpha_campaign = Campaign.objects.create(
            newsletter_site=self.site,
            subject='Alpha campaign',
            html_content='<p>Alpha</p>',
            text_content='Alpha',
        )
        zulu_campaign = Campaign.objects.create(
            newsletter_site=self.site,
            subject='Zulu campaign',
            html_content='<p>Zulu</p>',
            text_content='Zulu',
        )
        CampaignDelivery.objects.create(campaign=alpha_campaign, subscription=subscription)
        CampaignDelivery.objects.create(campaign=zulu_campaign, subscription=subscription)
        request = self.request_factory.get(
            '/admin/newsletter/campaigndelivery/',
            {'q': 'campaign', 'o': '0'},
        )
        request.user = self.make_staff_user('delivery-selector-sorting', 'view_campaigndelivery')
        request.user.is_verified = lambda: True

        response = self.delivery_admin.changelist_view(request)
        response.render()

        self.assertEqual(
            [row.campaign for row in response.context_data['cl'].result_list],
            [alpha_campaign, zulu_campaign],
        )
        self.assertContains(
            response,
            'class="sortable column-campaign_subject sorted ascending"',
        )
        self.assertContains(
            response,
            'href="?o=-0&amp;q=campaign"',
        )

        descending_request = self.request_factory.get(
            '/admin/newsletter/campaigndelivery/',
            {'o': '-0'},
        )
        descending_request.user = request.user
        descending_request.user.is_verified = lambda: True

        descending_response = self.delivery_admin.changelist_view(descending_request)

        self.assertEqual(
            [row.campaign for row in descending_response.context_data['cl'].result_list],
            [zulu_campaign, alpha_campaign],
        )

    def test_campaign_delivery_selector_supports_multiple_sorting_and_filters(self):
        second_site = NewsletterSite.objects.create(
            site_slug='second-site',
            name='Second site',
            domain='second.example.com',
            sender_name='Second site',
            sender_email='sender@second.example.com',
            home_url='https://second.example.com',
            privacy_url='https://second.example.com/privacy',
            email_header_text='Second site',
        )
        subscription = Subscription.objects.create(
            newsletter_site=self.site,
            email='person@example.com',
        )
        other_subscription = Subscription.objects.create(
            newsletter_site=second_site,
            email='other@example.com',
        )
        first_campaign = Campaign.objects.create(
            newsletter_site=self.site,
            subject='Same subject',
            html_content='<p>First</p>',
            text_content='First',
        )
        second_campaign = Campaign.objects.create(
            newsletter_site=second_site,
            subject='Same subject',
            html_content='<p>Second</p>',
            text_content='Second',
        )
        CampaignDelivery.objects.create(
            campaign=first_campaign,
            subscription=subscription,
            status=CampaignDelivery.Status.PENDING,
        )
        CampaignDelivery.objects.create(
            campaign=second_campaign,
            subscription=other_subscription,
            status=CampaignDelivery.Status.PENDING,
        )
        request = self.request_factory.get(
            '/admin/newsletter/campaigndelivery/',
            {'o': '0.-1', 'newsletter_site': str(self.site.pk), 'campaign__status__exact': 'draft'},
        )
        request.user = self.make_staff_user('delivery-selector-multiple-sorting', 'view_campaigndelivery')
        request.user.is_verified = lambda: True

        response = self.delivery_admin.changelist_view(request)
        response.render()

        self.assertEqual([row.campaign for row in response.context_data['cl'].result_list], [first_campaign])
        self.assertContains(response, 'class="sortable column-campaign_subject sorted ascending"')
        self.assertContains(response, 'class="sortable column-newsletter_site sorted descending"')
        self.assertContains(response, 'class="sortpriority"')

    def test_campaign_delivery_changelist_is_scoped_to_selected_campaign(self):
        subscription = Subscription.objects.create(
            newsletter_site=self.site,
            email='person@example.com',
        )
        selected_campaign = Campaign.objects.create(
            newsletter_site=self.site,
            subject='Selected campaign',
            html_content='<p>Selected</p>',
            text_content='Selected',
        )
        other_campaign = Campaign.objects.create(
            newsletter_site=self.site,
            subject='Other campaign',
            html_content='<p>Other</p>',
            text_content='Other',
        )
        selected_delivery = CampaignDelivery.objects.create(
            campaign=selected_campaign,
            subscription=subscription,
        )
        CampaignDelivery.objects.create(
            campaign=other_campaign,
            subscription=subscription,
        )
        request = self.request_factory.get(
            '/admin/newsletter/campaigndelivery/',
            {'campaign__id__exact': str(selected_campaign.pk)},
        )
        request.user = self.make_staff_user('delivery-scoped', 'view_campaigndelivery')
        request.user.is_verified = lambda: True

        response = self.delivery_admin.changelist_view(request)
        response.render()

        change_list = response.context_data['cl']
        self.assertEqual(list(change_list.queryset), [selected_delivery])
        self.assertNotIn('campaign', change_list.list_display)
        self.assertIn('subscription', change_list.list_display)
        self.assertEqual(
            response.context_data['title'],
            'Campaign delivery: Selected campaign',
        )

    def test_campaign_delivery_selector_requires_view_permission(self):
        campaign = Campaign.objects.create(
            newsletter_site=self.site,
            subject='Private campaign',
            html_content='<p>Private</p>',
            text_content='Private',
        )
        user = self.make_staff_user('delivery-no-permission')

        for query in ({}, {'campaign__id__exact': str(campaign.pk)}):
            with self.subTest(query=query):
                request = self.request_factory.get(
                    '/admin/newsletter/campaigndelivery/',
                    query,
                )
                request.user = user

                with self.assertRaises(PermissionDenied):
                    self.delivery_admin.changelist_view(request)

    def test_campaign_delivery_invalid_campaign_returns_404(self):
        request = self.request_factory.get(
            '/admin/newsletter/campaigndelivery/',
            {'campaign__id__exact': 'not-a-number'},
        )
        request.user = self.make_staff_user('delivery-invalid-campaign', 'view_campaigndelivery')

        with self.assertRaises(Http404):
            self.delivery_admin.changelist_view(request)

    def test_campaign_delivery_counts_link_to_scoped_changelist(self):
        subscription = Subscription.objects.create(
            newsletter_site=self.site,
            email='person@example.com',
        )
        campaign = Campaign.objects.create(
            newsletter_site=self.site,
            subject='Linked campaign',
            html_content='<p>News</p>',
            text_content='News',
        )
        CampaignDelivery.objects.create(campaign=campaign, subscription=subscription)
        request = self.request_factory.get('/admin/newsletter/campaign/')
        request.user = self.make_staff_user('campaign-link', 'view_campaign')
        annotated_campaign = self.campaign_admin.get_queryset(request).get(pk=campaign.pk)

        summary = str(self.campaign_admin.delivery_summary(annotated_campaign))

        self.assertIn(
            f'/admin/newsletter/campaigndelivery/?campaign__id__exact={campaign.pk}',
            summary,
        )
        self.assertIn('P 1 · Q 0 · S 0 · F 0 · U 0', summary)

    def test_campaign_cancel_get_does_not_change_scheduled_campaign(self):
        campaign = Campaign.objects.create(
            newsletter_site=self.site,
            subject='A useful update',
            html_content='<p>News</p>',
            text_content='News',
            status=Campaign.Status.SCHEDULED,
            scheduled_for=timezone.now() + timedelta(hours=1),
        )
        request = self.request_factory.get(
            f'/admin/newsletter/campaign/{campaign.pk}/cancel-schedule/',
        )
        request.user = self.make_staff_user(
            'campaign-change',
            'view_campaign',
            'change_campaign',
        )

        response = self.campaign_admin.cancel_schedule(request, campaign.pk)

        self.assertEqual(response.status_code, 302)
        campaign.refresh_from_db()
        self.assertEqual(campaign.status, Campaign.Status.SCHEDULED)

    def test_scheduled_campaign_change_form_uses_destructive_cancel_button(self):
        campaign = Campaign.objects.create(
            newsletter_site=self.site,
            subject='A useful update',
            html_content='<p>News</p>',
            text_content='News',
            status=Campaign.Status.SCHEDULED,
            scheduled_for=timezone.now() + timedelta(hours=1),
        )
        request = self.request_factory.get(
            f'/admin/newsletter/campaign/{campaign.pk}/change/',
        )
        request.user = self.make_staff_user(
            'campaign-change-form',
            'view_campaign',
            'change_campaign',
        )
        request.user.is_verified = lambda: True

        response = self.campaign_admin.changeform_view(request, str(campaign.pk))

        self.assertContains(response, 'class="newsletter-cancel-schedule-button"', html=False)

    def test_completed_campaign_change_form_loads(self):
        campaign = Campaign.objects.create(
            newsletter_site=self.site,
            subject='A useful update',
            html_content='<p>News</p>',
            text_content='News',
            status=Campaign.Status.COMPLETED,
            completed_at=timezone.now(),
            target_count=1,
        )
        request = self.request_factory.get(
            f'/admin/newsletter/campaign/{campaign.pk}/change/',
        )
        request.user = self.make_staff_user(
            'completed-campaign-change-form',
            'view_campaign',
            'change_campaign',
        )
        request.user.is_verified = lambda: True

        response = self.campaign_admin.changeform_view(request, str(campaign.pk))

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'A useful update')

    def test_campaign_schedule_page_loads_django_admin_date_time_selector(self):
        campaign = Campaign.objects.create(
            newsletter_site=self.site,
            subject='A useful update',
            html_content='<p>News</p>',
            text_content='News',
        )
        request = self.request_factory.get(
            f'/admin/newsletter/campaign/{campaign.pk}/schedule/',
        )
        request.user = self.make_staff_user(
            'campaign-scheduler',
            'view_campaign',
            'change_campaign',
        )
        request.user.is_verified = lambda: True

        response = self.campaign_admin.schedule(request, campaign.pk)

        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'class="vDateField"', html=False)
        self.assertContains(response, 'class="vTimeField"', html=False)
        self.assertContains(response, '/admin/jsi18n/', html=False)
        self.assertContains(response, 'admin/css/forms', html=False)
        self.assertContains(response, 'admin/js/core', html=False)
        self.assertContains(response, 'admin/js/calendar', html=False)
        self.assertContains(response, 'admin/js/admin/DateTimeShortcuts', html=False)

    def test_campaign_delivery_admin_is_read_only(self):
        request = self.request_factory.get('/admin/newsletter/campaigndelivery/')
        request.user = self.make_staff_user('delivery-viewer', 'view_campaigndelivery')

        self.assertFalse(self.delivery_admin.has_add_permission(request))
        self.assertFalse(self.delivery_admin.has_change_permission(request))
        self.assertFalse(self.delivery_admin.has_delete_permission(request))
        self.assertEqual(self.delivery_admin.get_actions(request), {})
        self.assertEqual(
            self.delivery_admin.get_actions(request, admin.ActionLocation.CHANGE_FORM),
            {},
        )

    def test_campaign_delivery_uses_requested_admin_label(self):
        self.assertEqual(CampaignDelivery._meta.verbose_name, 'Campaign delivery')
        self.assertEqual(CampaignDelivery._meta.verbose_name_plural, 'Campaign delivery')

    def test_campaign_delivery_post_office_reference_describes_missing_email_state(self):
        campaign = Campaign.objects.create(
            newsletter_site=self.site,
            subject='A useful update',
            html_content='<p>News</p>',
            text_content='News',
        )
        subscription = Subscription.objects.create(
            newsletter_site=self.site,
            email='person@example.com',
        )
        delivery = CampaignDelivery(campaign=campaign, subscription=subscription)

        self.assertEqual(self.delivery_admin.post_office_reference(delivery), 'Not queued')

        delivery.status = CampaignDelivery.Status.SKIPPED_UNSUBSCRIBED
        self.assertEqual(self.delivery_admin.post_office_reference(delivery), 'Not sent')

        delivery.status = CampaignDelivery.Status.FAILED
        self.assertEqual(self.delivery_admin.post_office_reference(delivery), 'Not created')

        delivery.status = CampaignDelivery.Status.QUEUED
        delivery.queued_at = timezone.now()
        self.assertEqual(
            self.delivery_admin.post_office_reference(delivery),
            'Removed by retention/deletion',
        )

        delivery.post_office_email = Email(pk=42)
        self.assertEqual(self.delivery_admin.post_office_reference(delivery), '#42')
