import logging
from urllib.parse import urlencode

from django.contrib import admin, messages
from django.conf import settings
from django.contrib.auth import get_permission_codename
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import DatabaseError
from django.db.models import Count, OuterRef, Q, Subquery
from django.http import Http404, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import path, reverse
from django.utils.html import format_html
from django.utils.translation import gettext_lazy as _

from .forms import (
    CampaignAdminForm,
    ConfirmActionForm,
    NewsletterImageDeleteForm,
    NewsletterImageReplacementForm,
    NewsletterSiteAdminForm,
    ScheduleCampaignForm,
    SubscriptionAdminForm,
    TestEmailForm,
)
from .email_rendering import get_template_availability, render_template_preview
from .email_templates import get_email_template_identity, NewsletterEmailTemplateError
from .models import Campaign, CampaignDelivery, NewsletterImage, NewsletterSite, Subscription
from .selectors import (
    can_mutate_newsletter_image,
    get_active_subscriber_count,
    get_campaign_with_delivery_counts,
    get_campaigns_with_delivery_counts,
    get_newsletter_image_campaign_usage,
    get_newsletter_image_changelist_queryset,
    get_newsletter_image_for_request,
    newsletter_image_has_hidden_campaign_usage,
    get_retryable_failed_deliveries,
)
from .image_services import (
    NewsletterImageStorageError,
    create_newsletter_image,
    delete_newsletter_image_file,
    discard_unassigned_newsletter_image,
    remove_campaign_feature_image,
    replace_newsletter_image,
    assign_campaign_feature_image,
)
from .services import (
    CAMPAIGN_TEMPLATE_UNAVAILABLE_ERROR,
    CampaignWorkflowError,
    NewsletterConfigurationError,
    cancel_scheduled_campaign,
    delete_subscription_data,
    preview_campaign,
    queue_test_campaign,
    request_campaign_send,
    retry_failed_deliveries,
    schedule_campaign,
    unsubscribe,
)

CAMPAIGN_FILTER_PARAMETER = 'campaign__id__exact'
CAMPAIGN_IMAGE_ACTION_STATE_ATTR = '_newsletter_campaign_image_action_state'


logger = logging.getLogger(__name__)


def _newsletter_image_state_is_consistent(image_id, *, expected_available):
    image = NewsletterImage.objects.filter(pk=image_id).only(
        'file', 'stable_path', 'width', 'height'
    ).first()
    if image is None or not image.stable_path:
        return False
    try:
        file_exists = image.file.storage.exists(image.stable_path)
    except OSError:
        return False
    if expected_available:
        return bool(
            image.file
            and image.file.name == image.stable_path
            and image.width > 0
            and image.height > 0
            and file_exists
        )
    return not image.file and image.width == 0 and image.height == 0 and not file_exists


class NewsletterAdminScopeMixin:
    """Provide one hook for the model-level newsletter queryset boundary."""

    def get_permission_scoped_queryset(self, request):
        return super().get_queryset(request)


class NewsletterSiteFilter(admin.SimpleListFilter):
    title = _('Newsletter site')
    parameter_name = 'newsletter_site'

    def lookups(self, request, model_admin):
        self.model = model_admin.model
        queryset = model_admin.get_queryset(request)
        if self.model in {Campaign, NewsletterImage}:
            return queryset.order_by('newsletter_site__name', 'newsletter_site_id').values_list(
                'newsletter_site_id', 'newsletter_site__name'
            ).distinct()
        return queryset.order_by('campaign__newsletter_site__name', 'campaign__newsletter_site_id').values_list(
            'campaign__newsletter_site_id', 'campaign__newsletter_site__name'
        ).distinct()

    def queryset(self, request, queryset):
        if self.value():
            if self.model in {Campaign, NewsletterImage}:
                field_name = 'newsletter_site_id'
            else:
                field_name = 'campaign__newsletter_site_id'
            return queryset.filter(**{field_name: self.value()})
        return queryset


@admin.register(NewsletterSite)
class NewsletterSiteAdmin(NewsletterAdminScopeMixin, admin.ModelAdmin):
    form = NewsletterSiteAdminForm
    actions = ('activate_selected',)
    list_display = ('name', 'site_slug', 'domain', 'sender_email', 'is_active', 'double_opt_in')
    list_filter = ('is_active', 'double_opt_in')
    search_fields = ('name', 'site_slug', 'domain', 'sender_email')
    readonly_fields = ('created_at', 'updated_at')
    ordering = ('name', 'pk')

    class Media:
        css = {'all': ('newsletter/admin/admin.css',)}

    def get_readonly_fields(self, request, obj=None):
        fields = tuple(super().get_readonly_fields(request, obj))
        return fields + (('email_template_status',) if obj is not None else ())

    def get_fieldsets(self, request, obj=None):
        fieldsets = super().get_fieldsets(request, obj)
        if obj is None:
            return fieldsets
        updated = []
        for title, options in fieldsets:
            fields = list(options.get('fields', ()))
            if 'email_template_status' not in fields:
                try:
                    index = fields.index('email_logo_alt') + 1
                except ValueError:
                    index = len(fields)
                fields.insert(index, 'email_template_status')
            updated.append((title, {**options, 'fields': tuple(fields)}))
        return updated

    @admin.display(description=_('Current email template'))
    def email_template_status(self, obj):
        status = get_template_availability(obj)
        template_name = status.name
        if status.uses_fallback:
            template_name = format_html('{} ({})', template_name, _('shared fallback'))
        preview_url = reverse(
            f'{self.admin_site.name}:newsletter_newslettersite_preview',
            args=(obj.pk,),
        )
        if status.available:
            return format_html(
                '<div class="newsletter-email-template-status">'
                '<p><strong>{}</strong></p>'
                '<p><a class="button" href="{}">{}</a></p>'
                '</div>',
                template_name,
                preview_url,
                _('Preview email template'),
            )
        return format_html(
            '<div class="newsletter-email-template-status newsletter-email-template-status--unavailable" role="alert">'
            '<h3>{}</h3><p>{}</p><p><strong>{}</strong></p><p><a class="button" href="{}">{}</a></p>'
            '</div>',
            _('Email template unavailable'),
            template_name,
            _(
                'Confirmation and campaign emails for this website are blocked until its email template is restored or corrected.'
            ),
            preview_url,
            _('Preview email template'),
        )

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.action(description=_('Activate selected newsletter sites'))
    def activate_selected(self, request, queryset):
        updated = queryset.update(is_active=True)
        self.message_user(
            request,
            _('%(count)s newsletter site(s) activated.') % {'count': updated},
            messages.SUCCESS,
        )

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                '<path:object_id>/preview/',
                self.admin_site.admin_view(self.preview_email_template),
                name='newsletter_newslettersite_preview',
            ),
        ]
        return custom_urls + urls

    def changeform_view(self, request, object_id=None, form_url='', extra_context=None):
        extra_context = {
            **(extra_context or {}),
            'newsletter_template_preview_url': (
                reverse(
                    f'{self.admin_site.name}:newsletter_newslettersite_preview',
                    args=(object_id,),
                )
                if object_id is not None else None
            ),
        }
        return super().changeform_view(request, object_id, form_url, extra_context)

    def preview_email_template(self, request, object_id):
        if request.method != 'GET':
            return HttpResponseNotAllowed(['GET'])
        site = self.get_object(request, object_id)
        if site is None:
            raise Http404
        if not self.has_view_permission(request, site):
            raise PermissionDenied
        template_name, uses_fallback = get_email_template_identity(site.site_slug)
        try:
            rendered = render_template_preview(site)
        except (NewsletterEmailTemplateError, CampaignWorkflowError):
            rendered = None
        request.current_app = self.admin_site.name
        response = render(request, 'admin/newsletter/site_preview.html', {
            **self.admin_site.each_context(request),
            'media': self.media,
            'site': site,
            'rendered': rendered,
            'site_change_url': reverse(
                f'{self.admin_site.name}:newsletter_newslettersite_change',
                args=(site.pk,),
            ),
            'template_name': template_name,
            'uses_fallback': uses_fallback,
            'title': _('Email template preview: %(name)s') % {'name': site.name},
        })
        response['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
        response['Cache-Control'] = 'private, no-store'
        return response

    # Keep the old method name available to integrations that instantiated the admin directly.
    preview_shell = preview_email_template


@admin.register(Subscription)
class SubscriptionAdmin(NewsletterAdminScopeMixin, admin.ModelAdmin):
    form = SubscriptionAdminForm
    actions = ('unsubscribe_selected', 'delete_selected')
    list_display = ('email', 'newsletter_site', 'status', 'source', 'created_at', 'activated_at', 'unsubscribed_at')
    list_filter = ('newsletter_site', 'status', 'source')
    search_fields = ('email',)
    ordering = ('-created_at', '-pk')
    add_fieldsets = ((None, {'fields': ('newsletter_site', 'email')}),)

    class Media:
        css = {'all': ('newsletter/admin/admin.css',)}

    def get_readonly_fields(self, request, obj=None):
        if obj is None:
            return ()
        return (
            'newsletter_site', 'email', 'status', 'source', 'confirmation_version', 'confirmation_requested_at',
            'confirmed_at', 'activated_at', 'unsubscribed_at', 'created_at', 'updated_at',
        )

    def save_model(self, request, obj, form, change):
        if change:
            return
        from .services import subscribe

        try:
            outcome = subscribe(obj.newsletter_site, obj.email, source=Subscription.Source.ADMIN)
        except (NewsletterConfigurationError, CampaignWorkflowError) as error:
            raise PermissionDenied(str(error)) from error
        persisted = outcome.subscription
        for field in obj._meta.concrete_fields:
            setattr(obj, field.attname, getattr(persisted, field.attname))
        obj._state.adding = False
        obj._state.db = persisted._state.db

    def has_delete_permission(self, request, obj=None):
        return self.has_privacy_delete_permission(request)

    def delete_model(self, request, obj):
        delete_subscription_data(obj)

    @admin.action(description=_('Unsubscribe selected subscribers'))
    def unsubscribe_selected(self, request, queryset):
        from .tokens import make_unsubscribe_token

        unsubscribed = 0
        for subscription in queryset.select_related('newsletter_site'):
            token = make_unsubscribe_token(subscription.newsletter_site.site_slug, subscription.public_id)
            outcome = unsubscribe(subscription.newsletter_site, token)
            if outcome.code == 'unsubscribed':
                unsubscribed += 1
        self.message_user(
            request,
            _('%(count)s subscriber(s) unsubscribed.') % {'count': unsubscribed},
            messages.SUCCESS,
        )

    @admin.action(
        description=_('Delete selected subscriptions'),
        permissions=('delete',),
    )
    def delete_selected(self, request, queryset):
        if request.POST.get('post'):
            deleted = 0
            for subscription in queryset:
                delete_subscription_data(subscription)
                deleted += 1
            self.message_user(
                request,
                _('%(count)s subscriber data record(s) deleted.') % {'count': deleted},
                messages.SUCCESS,
            )
            return None

        return render(request, 'admin/newsletter/subscription_bulk_delete.html', {
            **self.admin_site.each_context(request),
            'media': self.media,
            'title': _('Delete selected subscriptions'),
            'subscriptions': queryset,
            'action_checkbox_name': admin.helpers.ACTION_CHECKBOX_NAME,
            'select_across': request.POST.get('select_across', '0'),
        })

    def has_privacy_delete_permission(self, request):
        codename = get_permission_codename('delete', self.opts)
        return request.user.has_perm(f'{self.opts.app_label}.{codename}')

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path(
                '<path:object_id>/send-confirmation/',
                self.admin_site.admin_view(self.send_confirmation_email),
                name='newsletter_subscription_send_confirmation',
            ),
            path(
                '<path:object_id>/unsubscribe/',
                self.admin_site.admin_view(self.unsubscribe_subscription),
                name='newsletter_subscription_unsubscribe',
            ),
            path(
                '<path:object_id>/privacy-delete/',
                self.admin_site.admin_view(self.privacy_delete_subscription),
                name='newsletter_subscription_privacy_delete',
            ),
        ]
        return custom_urls + urls

    def send_confirmation_email(self, request, object_id):
        subscription = get_object_or_404(Subscription, pk=object_id)
        if not self.has_change_permission(request, subscription):
            raise PermissionDenied
        if request.method != 'POST':
            raise Http404

        from .services import resend_subscription_confirmation

        try:
            resend_subscription_confirmation(subscription)
        except (NewsletterConfigurationError, CampaignWorkflowError) as error:
            self.message_user(request, str(error), messages.ERROR)
        else:
            self.message_user(request, _('Confirmation email queued for %(email)s.') % {
                'email': subscription.email,
            }, messages.SUCCESS)
        return redirect('admin:newsletter_subscription_change', subscription.pk)

    def _action_context(self, request, subscription, action, title, message):
        return {
            **self.admin_site.each_context(request),
            'media': self.media,
            'subscription': subscription,
            'action': action,
            'title': title,
            'message': message,
        }

    def unsubscribe_subscription(self, request, object_id):
        subscription = get_object_or_404(Subscription, pk=object_id)
        if not self.has_change_permission(request, subscription):
            raise PermissionDenied
        if request.method == 'POST':
            from .tokens import make_unsubscribe_token

            token = make_unsubscribe_token(subscription.newsletter_site.site_slug, subscription.public_id)
            outcome = unsubscribe(subscription.newsletter_site, token)
            self.message_user(request, _('Subscription status: %(status)s.') % {'status': outcome.code}, messages.SUCCESS)
            return redirect('admin:newsletter_subscription_change', subscription.pk)
        return render(request, 'admin/newsletter/subscription_action.html', self._action_context(
            request, subscription, 'unsubscribe', _('Unsubscribe subscriber'),
            _('This immediately withdraws consent for this website only.'),
        ))

    def privacy_delete_subscription(self, request, object_id):
        subscription = get_object_or_404(Subscription, pk=object_id)
        if (
            not self.has_view_permission(request, subscription)
            or not self.has_privacy_delete_permission(request)
        ):
            raise PermissionDenied
        if request.method == 'POST':
            delete_subscription_data(subscription)
            self.message_user(request, _('Subscriber data was deleted for this website.'), messages.SUCCESS)
            return redirect('admin:newsletter_subscription_changelist')
        return render(request, 'admin/newsletter/subscription_action.html', self._action_context(
            request, subscription, 'privacy-delete', _('Delete subscriber data'),
            _('This removes the selected site subscription and retained raw email rows. Other site subscriptions are not changed.'),
        ))


class NewsletterImageAvailabilityFilter(admin.SimpleListFilter):
    title = _('Availability')
    parameter_name = 'availability'

    def lookups(self, request, model_admin):
        return (
            ('available', _('Available')),
            ('deleted', _('Deleted')),
        )

    def queryset(self, request, queryset):
        if self.value() == 'deleted':
            return queryset.filter(file='')
        if self.value() == 'available':
            return queryset.filter(file__gt='')
        return queryset


@admin.register(NewsletterImage)
class NewsletterImageAdmin(NewsletterAdminScopeMixin, admin.ModelAdmin):
    actions = None
    list_display = ('preview', 'name', 'stable_filename', 'newsletter_site', 'availability', 'usage_count', 'updated_at')
    list_display_links = ('name',)
    list_filter = (NewsletterImageAvailabilityFilter, NewsletterSiteFilter)
    search_fields = ('name', 'stable_path', 'newsletter_site__name')
    ordering = ('-created_at', '-pk')

    class Media:
        css = {'all': ('newsletter/admin/admin.css',)}

    def _campaign_admin(self):
        return self.admin_site._registry.get(Campaign)

    def has_module_permission(self, request):
        campaign_admin = self._campaign_admin()
        return bool(campaign_admin and campaign_admin.has_view_or_change_permission(request))

    def has_add_permission(self, request):
        return False

    def has_view_permission(self, request, obj=None):
        if obj is None:
            return self.has_module_permission(request)
        return get_newsletter_image_for_request(request, self.admin_site, obj.pk) is not None

    def has_change_permission(self, request, obj=None):
        if obj is None:
            campaign_admin = self._campaign_admin()
            return bool(campaign_admin and campaign_admin.has_change_permission(request))
        return can_mutate_newsletter_image(obj, request, self.admin_site)

    def has_delete_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        queryset = get_newsletter_image_changelist_queryset(
            request,
            self.admin_site,
            include_deleted=True,
        )
        if request.GET.get('availability') != 'deleted':
            queryset = queryset.filter(file__gt='')
        return queryset

    def get_actions(self, request, action_location=admin.ActionLocation.CHANGE_LIST):
        return {}

    @admin.display(description=_('Preview'))
    def preview(self, obj):
        if obj.file and obj.file.storage.exists(obj.file.name):
            return format_html(
                '<img class="newsletter-image-admin__thumbnail" src="{}" alt="">',
                obj.file.url,
            )
        return format_html(
            '<span class="newsletter-image-admin__placeholder">{}</span>',
            _('Deleted') if not obj.file else _('Unavailable'),
        )

    @admin.display(description=_('Stable filename'))
    def stable_filename(self, obj):
        return obj.stable_path.rsplit('/', 1)[-1]

    @admin.display(description=_('Availability'))
    def availability(self, obj):
        if not obj.file:
            return _('Deleted')
        return _('Available') if obj.file.storage.exists(obj.file.name) else _('Unavailable')

    @admin.display(description=_('Campaign usage'), ordering='campaign_usage_count')
    def usage_count(self, obj):
        return getattr(obj, 'campaign_usage_count', 0)

    def _get_image(self, request, object_id):
        image = get_newsletter_image_for_request(request, self.admin_site, object_id)
        if image is None:
            raise Http404
        return image

    def _context(self, request, image, *, usage, hidden_usage=False, can_mutate=False, form=None, action=None):
        change_url = reverse(f'{self.admin_site.name}:newsletter_newsletterimage_change', args=(image.pk,))
        usage_rows = [
            {
                'campaign': campaign,
                'url': reverse(f'{self.admin_site.name}:newsletter_campaign_change', args=(campaign.pk,)),
            }
            for campaign in usage
        ]
        image_has_file = bool(image.file)
        image_available = bool(image.file and image.file.storage.exists(image.file.name))
        context = {
            **self.admin_site.each_context(request),
            'media': self.media,
            'image': image,
            'usage': usage,
            'usage_rows': usage_rows,
            'hidden_usage': hidden_usage,
            'can_mutate': can_mutate,
            'image_available': image_available,
            'image_unavailable': image_has_file and not image_available,
            'image_change_url': change_url,
            'image_changelist_url': reverse(f'{self.admin_site.name}:newsletter_newsletterimage_changelist'),
            'replace_url': reverse(f'{self.admin_site.name}:newsletter_newsletterimage_replace', args=(image.pk,)),
            'delete_file_url': reverse(f'{self.admin_site.name}:newsletter_newsletterimage_delete_file', args=(image.pk,)),
            'title': image.name,
            'action': action,
            'form': form,
        }
        if image.file and image.file.storage.exists(image.file.name):
            context['image_url'] = image.file.url
        return context

    def _render_page(self, request, template_name, context):
        request.current_app = self.admin_site.name
        response = render(request, template_name, context)
        response['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
        response['Cache-Control'] = 'private, no-store'
        return response

    def change_view(self, request, object_id, form_url='', extra_context=None):
        if request.method != 'GET':
            return HttpResponseNotAllowed(['GET'])
        image = self._get_image(request, object_id)
        if not self.has_view_permission(request, image):
            raise PermissionDenied
        usage = get_newsletter_image_campaign_usage(image, request, self.admin_site)
        hidden_usage = newsletter_image_has_hidden_campaign_usage(image, request, self.admin_site)
        return self._render_page(request, 'admin/newsletter/newsletterimage/change_form.html', self._context(
            request,
            image,
            usage=usage,
            hidden_usage=hidden_usage,
            can_mutate=can_mutate_newsletter_image(image, request, self.admin_site),
        ))

    def get_urls(self):
        custom_urls = [
            path(
                '<path:object_id>/replace/',
                self.admin_site.admin_view(self.replace),
                name='newsletter_newsletterimage_replace',
            ),
            path(
                '<path:object_id>/delete-file/',
                self.admin_site.admin_view(self.delete_file),
                name='newsletter_newsletterimage_delete_file',
            ),
        ]
        return custom_urls + super().get_urls()

    def replace(self, request, object_id):
        if request.method not in {'GET', 'POST'}:
            return HttpResponseNotAllowed(['GET', 'POST'])
        image = self._get_image(request, object_id)
        usage = get_newsletter_image_campaign_usage(image, request, self.admin_site)
        hidden_usage = newsletter_image_has_hidden_campaign_usage(image, request, self.admin_site)
        can_mutate = can_mutate_newsletter_image(image, request, self.admin_site)
        form = NewsletterImageReplacementForm(request.POST or None, request.FILES or None) if can_mutate else None
        if request.method == 'POST' and can_mutate and form.is_valid():
            try:
                replace_newsletter_image(image, form.cleaned_data['upload'])
            except (DatabaseError, ValidationError, NewsletterImageStorageError, OSError):
                form.add_error(None, _('The image could not be changed. Return to the image and try again.'))
            else:
                if not _newsletter_image_state_is_consistent(image.pk, expected_available=True):
                    form.add_error(None, _('The image change could not be confirmed. Return to the image and try again.'))
                else:
                    self.message_user(request, _('The newsletter image was replaced.'), messages.SUCCESS)
                    return redirect(f'{self.admin_site.name}:newsletter_newsletterimage_change', image.pk)
        return self._render_page(request, 'admin/newsletter/newsletterimage/action_form.html', self._context(
            request,
            image,
            usage=usage,
            hidden_usage=hidden_usage,
            can_mutate=can_mutate,
            form=form,
            action='replace',
        ))

    def delete_file(self, request, object_id):
        if request.method not in {'GET', 'POST'}:
            return HttpResponseNotAllowed(['GET', 'POST'])
        image = self._get_image(request, object_id)
        usage = get_newsletter_image_campaign_usage(image, request, self.admin_site)
        hidden_usage = newsletter_image_has_hidden_campaign_usage(image, request, self.admin_site)
        can_mutate = can_mutate_newsletter_image(image, request, self.admin_site)
        form = NewsletterImageDeleteForm(request.POST or None) if can_mutate else None
        if request.method == 'POST' and can_mutate and form.is_valid():
            try:
                delete_newsletter_image_file(image)
            except (DatabaseError, ValidationError, NewsletterImageStorageError, OSError):
                form.add_error(None, _('The image could not be deleted. Return to the image and try again.'))
            else:
                if not _newsletter_image_state_is_consistent(image.pk, expected_available=False):
                    form.add_error(None, _('The image deletion could not be confirmed. Return to the image and try again.'))
                else:
                    self.message_user(
                        request,
                        _('The newsletter image file was deleted. Its URL was retained for restoration.'),
                        messages.SUCCESS,
                    )
                    return redirect(f'{self.admin_site.name}:newsletter_newsletterimage_changelist')
        return self._render_page(request, 'admin/newsletter/newsletterimage/action_form.html', self._context(
            request,
            image,
            usage=usage,
            hidden_usage=hidden_usage,
            can_mutate=can_mutate,
            form=form,
            action='delete',
        ))


@admin.register(Campaign)
class CampaignAdmin(NewsletterAdminScopeMixin, admin.ModelAdmin):
    form = CampaignAdminForm
    actions = ('cancel_selected_scheduled',)
    list_display = ('subject', 'newsletter_site', 'status', 'scheduled_for', 'updated_at')
    list_filter = (NewsletterSiteFilter, 'status')
    search_fields = ('subject',)
    ordering = ('-created_at', '-pk')
    readonly_lifecycle_fields = (
        'status', 'scheduled_for', 'send_requested_at', 'sending_started_at', 'completed_at', 'target_count',
        'rendering_snapshot', 'last_error', 'created_at', 'updated_at',
    )

    class Media:
        css = {'all': ('newsletter/admin/admin.css',)}

    def get_fieldsets(self, request, obj=None):
        if obj is None:
            return super().get_fieldsets(request, obj)
        return ((None, {
            'fields': (
                'newsletter_site',
                'subject',
                'featured_image_upload',
                'featured_image_preview',
                'remove_featured_image',
                'html_content',
                'text_content',
                *self.readonly_lifecycle_fields,
            ),
        }),)

    def get_queryset(self, request):
        return get_campaigns_with_delivery_counts(self.get_permission_scoped_queryset(request))

    def get_readonly_fields(self, request, obj=None):
        preview_fields = ('featured_image_preview',) if obj is not None else ()
        if obj is None or obj.status in {Campaign.Status.DRAFT, Campaign.Status.SCHEDULED}:
            return self.readonly_lifecycle_fields + preview_fields
        return self.readonly_lifecycle_fields + ('newsletter_site', 'subject', 'html_content', 'text_content') + preview_fields

    @admin.display(description=_('Featured image'))
    def featured_image_preview(self, obj):
        image = getattr(obj, 'featured_image', None)
        if image is None:
            return _('No featured image assigned.')
        image_url = None
        if image.file and image.file.storage.exists(image.file.name):
            image_url = image.file.url
        manage_url = reverse(f'{self.admin_site.name}:newsletter_newsletterimage_change', args=(image.pk,))
        if image_url:
            return format_html(
                '<div class="newsletter-campaign-image-preview">'
                '<img src="{}" alt=""><p>{}</p><p><a href="{}">{}</a></p></div>',
                image_url,
                image.name,
                manage_url,
                _('Manage image'),
            )
        return format_html(
            '<div class="newsletter-campaign-image-preview" role="status">'
            '<p>{}</p><p><a href="{}">{}</a></p></div>',
            _('The assigned image is currently unavailable.'),
            manage_url,
            _('Manage image'),
        )

    def _image_action_requested(self, request):
        return bool(
            request.method == 'POST'
            and (
                request.FILES.get('featured_image_upload')
                or request.POST.get('remove_featured_image')
            )
        )

    def _image_action_is_consistent(self, request):
        state = getattr(request, CAMPAIGN_IMAGE_ACTION_STATE_ATTR, None)
        if state is None:
            return True
        campaign = Campaign.objects.filter(pk=state['campaign_id']).only('featured_image_id').first()
        if campaign is None or campaign.featured_image_id != state['image_id']:
            return False
        if state['image_id'] is None:
            return True
        return _newsletter_image_state_is_consistent(state['image_id'], expected_available=True)

    def _image_action_retry_response(self, request, object_id=None):
        state = getattr(request, CAMPAIGN_IMAGE_ACTION_STATE_ATTR, None) or {}
        campaign_id = state.get('campaign_id') or object_id
        self.message_user(
            request,
            _('The featured image change could not be completed. Return to the campaign and try again.'),
            messages.ERROR,
        )
        if campaign_id and Campaign.objects.filter(pk=campaign_id).exists():
            return redirect(f'{self.admin_site.name}:newsletter_campaign_change', campaign_id)
        return redirect(f'{self.admin_site.name}:newsletter_campaign_add')

    def changeform_view(self, request, object_id=None, form_url='', extra_context=None):
        image_action_requested = self._image_action_requested(request)
        try:
            response = super().changeform_view(request, object_id, form_url, extra_context)
        except (DatabaseError, NewsletterImageStorageError, OSError, ValidationError):
            if not image_action_requested:
                raise
            logger.exception('Campaign featured image action failed for campaign %s', object_id or 'new')
            return self._image_action_retry_response(request, object_id)
        if image_action_requested and not self._image_action_is_consistent(request):
            logger.error('Campaign featured image action could not be confirmed for campaign %s', object_id or 'new')
            return self._image_action_retry_response(request, object_id)
        return response

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        cleaned_data = getattr(form, 'cleaned_data', {}) or {}
        upload = cleaned_data.get('featured_image_upload')
        remove = cleaned_data.get('remove_featured_image')
        current_image = getattr(obj, 'featured_image', None)
        if upload:
            if current_image is None:
                created_image = create_newsletter_image(obj.newsletter_site, upload, request.user)
                try:
                    obj.featured_image = assign_campaign_feature_image(obj, created_image).featured_image
                except Exception:
                    discard_unassigned_newsletter_image(created_image)
                    raise
            else:
                obj.featured_image = replace_newsletter_image(current_image, upload)
        elif remove and current_image is not None:
            obj.featured_image = remove_campaign_feature_image(obj).featured_image
        if upload or remove:
            setattr(request, CAMPAIGN_IMAGE_ACTION_STATE_ATTR, {
                'campaign_id': obj.pk,
                'image_id': obj.featured_image_id,
            })

    @admin.display(description='Delivery counts')
    def delivery_summary(self, obj):
        summary_values = (
            obj.pending_count,
            obj.queued_count,
            obj.sent_count,
            obj.failed_count,
            obj.skipped_count,
        )
        if not obj.delivery_count:
            return format_html('P {} · Q {} · S {} · F {} · U {}', *summary_values)
        delivery_url = '{}?{}'.format(
            reverse('admin:newsletter_campaigndelivery_changelist'),
            urlencode({CAMPAIGN_FILTER_PARAMETER: obj.pk}),
        )
        return format_html(
            '<a href="{}">P {} · Q {} · S {} · F {} · U {}</a>',
            delivery_url,
            *summary_values,
        )

    def has_delete_permission(self, request, obj=None):
        return obj is None or obj.status in {Campaign.Status.DRAFT, Campaign.Status.SCHEDULED}

    @admin.action(description=_('Cancel selected scheduled campaigns'))
    def cancel_selected_scheduled(self, request, queryset):
        cancelled = 0
        for campaign in queryset.filter(status=Campaign.Status.SCHEDULED):
            try:
                cancel_scheduled_campaign(campaign)
            except CampaignWorkflowError:
                continue
            cancelled += 1
        self.message_user(
            request,
            _('%(count)s scheduled campaign(s) cancelled.') % {'count': cancelled},
            messages.SUCCESS,
        )

    def get_urls(self):
        urls = super().get_urls()
        custom_urls = [
            path('<path:object_id>/preview/', self.admin_site.admin_view(self.preview), name='newsletter_campaign_preview'),
            path('<path:object_id>/test/', self.admin_site.admin_view(self.test), name='newsletter_campaign_test'),
            path('<path:object_id>/send/', self.admin_site.admin_view(self.send), name='newsletter_campaign_send'),
            path('<path:object_id>/schedule/', self.admin_site.admin_view(self.schedule), name='newsletter_campaign_schedule'),
            path('<path:object_id>/cancel-schedule/', self.admin_site.admin_view(self.cancel_schedule), name='newsletter_campaign_cancel_schedule'),
            path('<path:object_id>/retry-failures/', self.admin_site.admin_view(self.retry_failures), name='newsletter_campaign_retry_failures'),
        ]
        return custom_urls + urls

    def _get_campaign(self, request, object_id):
        campaign = get_campaign_with_delivery_counts(object_id)
        if campaign is None:
            raise Http404
        return campaign

    def _action_context(self, request, campaign, **extra):
        return {
            **self.admin_site.each_context(request),
            'media': self.media,
            'campaign': campaign,
            'title': campaign.subject,
            **extra,
        }

    def preview(self, request, object_id):
        campaign = self._get_campaign(request, object_id)
        if not self.has_view_permission(request, campaign):
            raise PermissionDenied
        try:
            rendered = preview_campaign(
                campaign,
                preview_media_origin=(request.build_absolute_uri('/')[:-1] if settings.DEBUG else None),
            )
        except (NewsletterEmailTemplateError, CampaignWorkflowError):
            rendered = None
        return render(request, 'admin/newsletter/campaign_preview.html', self._action_context(
            request,
            campaign,
            rendered=rendered,
            template_error=(CAMPAIGN_TEMPLATE_UNAVAILABLE_ERROR if rendered is None else None),
        ))

    def test(self, request, object_id):
        campaign = self._get_campaign(request, object_id)
        if not self.has_change_permission(request, campaign):
            raise PermissionDenied
        form = TestEmailForm(request.POST or None)
        if request.method == 'POST' and form.is_valid():
            try:
                queue_test_campaign(campaign, form.cleaned_data['recipient'])
            except (NewsletterConfigurationError, CampaignWorkflowError) as error:
                form.add_error(None, str(error))
            else:
                self.message_user(request, _('The marked test email was queued.'), messages.SUCCESS)
                return redirect('admin:newsletter_campaign_change', campaign.pk)
        return render(request, 'admin/newsletter/action_form.html', self._action_context(
            request, campaign, form=form, action_title=_('Send test email'), action_description=_('This does not change campaign counts or subscriber state.'),
        ))

    def send(self, request, object_id):
        campaign = self._get_campaign(request, object_id)
        if not self.has_change_permission(request, campaign):
            raise PermissionDenied
        form = ConfirmActionForm(request.POST or None)
        if request.method == 'POST' and form.is_valid():
            try:
                request_campaign_send(campaign)
            except (NewsletterConfigurationError, CampaignWorkflowError) as error:
                form.add_error(None, str(error))
            else:
                self.message_user(request, _('Campaign queued for gradual delivery.'), messages.SUCCESS)
                return redirect('admin:newsletter_campaign_change', campaign.pk)
        return render(request, 'admin/newsletter/action_form.html', self._action_context(
            request, campaign, form=form, action_title=_('Send campaign'),
            action_description=_('Send this campaign to %(count)s active subscribers from %(site)s?') % {
                'count': get_active_subscriber_count(campaign), 'site': campaign.newsletter_site.name,
            },
        ))

    def schedule(self, request, object_id):
        campaign = self._get_campaign(request, object_id)
        if not self.has_change_permission(request, campaign):
            raise PermissionDenied
        form = ScheduleCampaignForm(request.POST or None)
        if request.method == 'POST' and form.is_valid():
            try:
                schedule_campaign(campaign, form.cleaned_data['scheduled_for'])
            except (NewsletterConfigurationError, CampaignWorkflowError) as error:
                form.add_error(None, str(error))
            else:
                return redirect('admin:newsletter_campaign_change', campaign.pk)
        return render(request, 'admin/newsletter/action_form.html', self._action_context(
            request, campaign, form=form, action_title=_('Schedule campaign'), action_description='',
        ))

    def cancel_schedule(self, request, object_id):
        campaign = self._get_campaign(request, object_id)
        if not self.has_change_permission(request, campaign):
            raise PermissionDenied
        if request.method != 'POST':
            return redirect('admin:newsletter_campaign_change', campaign.pk)
        try:
            cancel_scheduled_campaign(campaign)
        except CampaignWorkflowError as error:
            self.message_user(request, str(error), messages.ERROR)
        else:
            self.message_user(request, _('Campaign returned to draft.'), messages.SUCCESS)
        return redirect('admin:newsletter_campaign_change', campaign.pk)

    def retry_failures(self, request, object_id):
        campaign = self._get_campaign(request, object_id)
        if not self.has_change_permission(request, campaign):
            raise PermissionDenied
        form = ConfirmActionForm(request.POST or None)
        eligible_count = get_retryable_failed_deliveries(campaign).count()
        if request.method == 'POST' and form.is_valid():
            try:
                retried = retry_failed_deliveries(campaign)
            except (NewsletterConfigurationError, CampaignWorkflowError) as error:
                form.add_error(None, str(error))
            else:
                self.message_user(request, _('%(count)s failed deliveries queued for retry.') % {'count': retried}, messages.SUCCESS)
                return redirect('admin:newsletter_campaign_change', campaign.pk)
        return render(request, 'admin/newsletter/action_form.html', self._action_context(
            request, campaign, form=form, action_title=_('Retry failed deliveries'),
            action_description=_('%(count)s eligible failed deliveries will be queued again.') % {'count': eligible_count},
        ))


@admin.register(CampaignDelivery)
class CampaignDeliveryAdmin(NewsletterAdminScopeMixin, admin.ModelAdmin):
    campaign_filter_parameter = CAMPAIGN_FILTER_PARAMETER
    actions = ('retry_selected_failed',)
    list_display = (
        'campaign_subject', 'newsletter_site', 'campaign_status', 'total_deliveries',
        'pending_deliveries', 'queued_deliveries', 'sent_deliveries', 'failed_deliveries', 'skipped_deliveries',
        'campaign_updated_at',
    )
    delivery_list_display = ('subscription', 'status', 'post_office_reference', 'queued_at', 'sent_at', 'failed_at')
    list_display_links = None
    list_filter = (NewsletterSiteFilter, 'campaign__status')
    search_fields = ('campaign__subject', 'campaign__newsletter_site__name')
    readonly_fields = [field.name for field in CampaignDelivery._meta.fields]
    ordering = ('-created_at', '-pk')
    list_select_related = ('campaign', 'campaign__newsletter_site', 'subscription', 'post_office_email')

    class Media:
        css = {'all': ('newsletter/admin/admin.css',)}

    def _get_selected_campaign(self, request):
        if hasattr(request, '_newsletter_selected_campaign'):
            return request._newsletter_selected_campaign
        campaign_id = request.GET.get(self.campaign_filter_parameter)
        if not campaign_id:
            campaign = None
        else:
            try:
                campaign_pk = int(campaign_id)
            except (TypeError, ValueError) as error:
                raise Http404 from error
            campaign = get_object_or_404(Campaign.objects.select_related('newsletter_site'), pk=campaign_pk)
        request._newsletter_selected_campaign = campaign
        return campaign

    def changelist_view(self, request, extra_context=None):
        if not self.has_view_or_change_permission(request):
            raise PermissionDenied
        campaign = self._get_selected_campaign(request)
        raw_ordering = request.GET.get('o', '')
        if campaign is None and raw_ordering and not all(
            part.removeprefix('-').isdigit() for part in raw_ordering.replace(',', '.').split('.')
        ):
            legacy_ordering = request.GET.copy()
            ordering_map = {
                'subject': 0, 'newsletter_site': 1, 'status': 2, 'total': 3,
                'pending': 4, 'queued': 5, 'sent': 6, 'failed': 7, 'skipped': 8, 'updated_at': 9,
            }
            parts = []
            for item in raw_ordering.split(','):
                prefix = '-' if item.startswith('-') else ''
                key = item.removeprefix('-')
                if key in ordering_map:
                    parts.append(f'{prefix}{ordering_map[key]}')
            if parts:
                legacy_ordering['o'] = '.'.join(parts)
                request.GET = legacy_ordering
        context = {
            'title': (
                _('Campaign delivery: %(campaign)s') % {'campaign': campaign.subject}
                if campaign else _('Select a campaign')
            ),
            **(extra_context or {}),
        }
        return super().changelist_view(request, extra_context=context)

    def get_queryset(self, request):
        queryset = self.get_permission_scoped_queryset(request)
        campaign = getattr(request, '_newsletter_selected_campaign', None)
        if campaign is not None:
            queryset = queryset.filter(campaign=campaign)
            return queryset
        first_delivery = queryset.filter(campaign_id=OuterRef('campaign_id')).order_by('pk')
        return queryset.filter(pk=Subquery(first_delivery.values('pk')[:1])).annotate(
            delivery_count=Count('campaign__deliveries'),
            pending_count=Count('campaign__deliveries', filter=Q(campaign__deliveries__status=CampaignDelivery.Status.PENDING)),
            queued_count=Count('campaign__deliveries', filter=Q(campaign__deliveries__status=CampaignDelivery.Status.QUEUED)),
            sent_count=Count('campaign__deliveries', filter=Q(campaign__deliveries__status=CampaignDelivery.Status.SENT)),
            failed_count=Count('campaign__deliveries', filter=Q(campaign__deliveries__status=CampaignDelivery.Status.FAILED)),
            skipped_count=Count('campaign__deliveries', filter=Q(campaign__deliveries__status=CampaignDelivery.Status.SKIPPED_UNSUBSCRIBED)),
        )

    def get_list_display(self, request):
        if getattr(request, '_newsletter_selected_campaign', None) is not None:
            return self.delivery_list_display
        return super().get_list_display(request)

    @admin.display(ordering='campaign__subject', description=_('Subject'))
    def campaign_subject(self, obj):
        return format_html(
            '<a href="{}">{}</a>',
            '{}?{}'.format(
                reverse('admin:newsletter_campaigndelivery_changelist'),
                urlencode({CAMPAIGN_FILTER_PARAMETER: obj.campaign_id}),
            ),
            obj.campaign.subject,
        )

    @admin.display(ordering='campaign__newsletter_site__name', description=_('Newsletter site'))
    def newsletter_site(self, obj):
        return obj.campaign.newsletter_site

    @admin.display(ordering='campaign__status', description=_('Status'))
    def campaign_status(self, obj):
        return obj.campaign.get_status_display()

    @admin.display(ordering='delivery_count', description=_('Total'))
    def total_deliveries(self, obj):
        return obj.delivery_count

    @admin.display(ordering='pending_count', description=_('Pending'))
    def pending_deliveries(self, obj):
        return obj.pending_count

    @admin.display(ordering='queued_count', description=_('Queued'))
    def queued_deliveries(self, obj):
        return obj.queued_count

    @admin.display(ordering='sent_count', description=_('Sent'))
    def sent_deliveries(self, obj):
        return obj.sent_count

    @admin.display(ordering='failed_count', description=_('Failed'))
    def failed_deliveries(self, obj):
        return obj.failed_count

    @admin.display(ordering='skipped_count', description=_('Skipped'))
    def skipped_deliveries(self, obj):
        return obj.skipped_count

    @admin.display(ordering='campaign__updated_at', description=_('Updated at'))
    def campaign_updated_at(self, obj):
        return obj.campaign.updated_at

    @admin.display(description='Post Office email')
    def post_office_reference(self, obj):
        if obj.post_office_email_id:
            return f'#{obj.post_office_email_id}'
        if obj.status == CampaignDelivery.Status.PENDING:
            return 'Not queued'
        if obj.status == CampaignDelivery.Status.SKIPPED_UNSUBSCRIBED:
            return 'Not sent'
        if obj.status == CampaignDelivery.Status.FAILED and obj.queued_at is None:
            return 'Not created'
        return 'Removed by retention/deletion'

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_actions(self, request, action_location=admin.ActionLocation.CHANGE_LIST):
        if action_location != admin.ActionLocation.CHANGE_LIST:
            return {}
        if not request.user.has_perm('newsletter.change_campaign'):
            return {}
        action = self.retry_selected_failed
        return {
            'retry_selected_failed': (action, 'retry_selected_failed', action.short_description),
        }

    @admin.action(description=_('Retry selected failed deliveries'))
    def retry_selected_failed(self, request, queryset):
        retried = 0
        campaign_ids = queryset.filter(status=CampaignDelivery.Status.FAILED).values_list('campaign_id', flat=True).distinct()
        for campaign in Campaign.objects.filter(pk__in=campaign_ids):
            try:
                retried += retry_failed_deliveries(campaign)
            except CampaignWorkflowError:
                continue
        self.message_user(
            request,
            _('%(count)s failed delivery(ies) queued for retry.') % {'count': retried},
            messages.SUCCESS,
        )
