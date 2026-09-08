import logging
from urllib.parse import urlencode

from django.core.exceptions import PermissionDenied
from django.db import DatabaseError
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _, ngettext

from .forms import NewsletterDashboardFilterForm
from .models import Campaign, CampaignDelivery, NewsletterSite, Subscription
from .selectors import (
    DashboardReadinessSummary,
    NewsletterDashboardPermissions,
    get_dashboard_delivery_summary,
    get_dashboard_readiness_summary,
    get_dashboard_recent_campaigns,
    get_dashboard_subscriber_summary,
    get_dashboard_visible_sites,
)


logger = logging.getLogger(__name__)

FILTER_PARAMETER = 'site'

READINESS_REASON_LABELS = {
    'inactive': _('This newsletter website is inactive.'),
    'public_configuration': _('Public website configuration is incomplete.'),
    'sender_configuration': _('Sender configuration is incomplete.'),
    'email_branding': _('Email branding is incomplete.'),
    'email_template': _('The website email template is unavailable.'),
    'newsletter_configuration': _('Newsletter configuration is incomplete.'),
}


def get_newsletter_dashboard_permissions(request, *, admin_site):
    registry = admin_site._registry
    site_admin = registry.get(NewsletterSite)
    subscription_admin = registry.get(Subscription)
    campaign_admin = registry.get(Campaign)
    delivery_admin = registry.get(CampaignDelivery)

    def can_view_or_change(model_admin):
        return bool(model_admin and (
            model_admin.has_view_permission(request)
            or model_admin.has_change_permission(request)
        ))

    delivery_view = bool(
        delivery_admin
        and request.user.has_perm('newsletter.view_campaigndelivery')
        and delivery_admin.has_view_permission(request)
    )
    return NewsletterDashboardPermissions(
        site_admin=site_admin,
        subscription_admin=subscription_admin,
        campaign_admin=campaign_admin,
        delivery_admin=delivery_admin,
        site_view_or_change=can_view_or_change(site_admin),
        site_add=bool(site_admin and site_admin.has_add_permission(request)),
        subscription_view_or_change=can_view_or_change(subscription_admin),
        campaign_view_or_change=can_view_or_change(campaign_admin),
        delivery_view=delivery_view,
    )


def get_newsletter_attention_items(request, *, admin_site):
    """Return compact, permission-aware newsletter warnings for admin index."""
    permissions = get_newsletter_dashboard_permissions(request, admin_site=admin_site)
    if not permissions.can_open_dashboard:
        return ()

    try:
        visible_sites = get_dashboard_visible_sites(request, admin_site, permissions)
        site_ids = [site.pk for site in visible_sites]
        items = []

        if permissions.site_view_or_change:
            readiness = get_dashboard_readiness_summary(visible_sites)
            if readiness.warnings:
                items.append({
                    'label': ngettext(
                        '%(count)d newsletter website needs attention',
                        '%(count)d newsletter websites need attention',
                        len(readiness.warnings),
                    ) % {'count': len(readiness.warnings)},
                    'url': _admin_url(admin_site, 'newsletter_dashboard'),
                })
            if readiness.delivery_disabled:
                items.append({
                    'label': _('Newsletter delivery is disabled'),
                    'url': _admin_url(admin_site, 'newsletter_dashboard'),
                })

        if permissions.delivery_view and site_ids:
            delivery_summary = get_dashboard_delivery_summary(
                permissions.delivery_admin.get_permission_scoped_queryset(request),
                site_ids,
            )
            if delivery_summary.failed_count:
                items.append({
                    'label': ngettext(
                        '%(count)d failed newsletter delivery',
                        '%(count)d failed newsletter deliveries',
                        delivery_summary.failed_count,
                    ) % {'count': delivery_summary.failed_count},
                    'url': _admin_url(admin_site, 'newsletter_dashboard'),
                })
            if delivery_summary.queued_count:
                items.append({
                    'label': ngettext(
                        '%(count)d newsletter delivery is queued',
                        '%(count)d newsletter deliveries are queued',
                        delivery_summary.queued_count,
                    ) % {'count': delivery_summary.queued_count},
                    'url': _admin_url(admin_site, 'newsletter_dashboard'),
                })
    except DatabaseError:
        logger.exception('Newsletter attention summary failed')
        return ()

    return tuple(items)


def _admin_url(admin_site, name, *, args=(), query=None):
    url = reverse(f'{admin_site.name}:{name}', args=args)
    if query:
        url = f'{url}?{urlencode(query)}'
    return url


def _localtime_or_none(value):
    if value is None:
        return None
    return timezone.localtime(value) if timezone.is_aware(value) else value


def _dashboard_context(request, admin_site, *, permissions, **extra):
    request.current_app = admin_site.name
    context = admin_site.each_context(request)
    context.update({
        'title': _('Newsletter dashboard'),
        'admin_index_url': _admin_url(admin_site, 'index'),
        'newsletter_app_url': _admin_url(admin_site, 'app_list', args=('newsletter',)),
        'dashboard_url': _admin_url(admin_site, 'newsletter_dashboard'),
        'permissions': permissions,
        **extra,
    })
    return context


def _robots_response(response):
    response['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
    return response


def _unavailable_response(request, admin_site, permissions):
    response = render(
        request,
        'admin/newsletter/dashboard.html',
        _dashboard_context(
            request,
            admin_site,
            permissions=permissions,
            dashboard_unavailable=True,
            dashboard_error=_('The newsletter dashboard is temporarily unavailable. Try again or open the Newsletter section.'),
        ),
        status=503,
    )
    return _robots_response(response)


def _subscriber_presentations(summary, *, admin_site, selected_site_id):
    def subscription_url(site_id=None, status=None):
        query = {}
        if site_id is not None:
            query['newsletter_site__id__exact'] = site_id
        if status is not None:
            query['status__exact'] = status
        return _admin_url(admin_site, 'newsletter_subscription_changelist', query=query)

    return {
        'active_count': summary.active_count,
        'active_url': subscription_url(selected_site_id, Subscription.Status.ACTIVE),
        'pending_count': summary.pending_count,
        'pending_url': subscription_url(selected_site_id, Subscription.Status.PENDING),
        'unsubscribed_count': summary.unsubscribed_count,
        'unsubscribed_url': subscription_url(selected_site_id, Subscription.Status.UNSUBSCRIBED),
        'total_count': summary.total_count,
        'total_url': subscription_url(selected_site_id),
        'site_rows': tuple({
            'site_id': row.site_id,
            'site_name': row.site_name,
            'active_count': row.active_count,
            'active_url': subscription_url(row.site_id, Subscription.Status.ACTIVE),
            'pending_count': row.pending_count,
            'pending_url': subscription_url(row.site_id, Subscription.Status.PENDING),
            'unsubscribed_count': row.unsubscribed_count,
            'unsubscribed_url': subscription_url(row.site_id, Subscription.Status.UNSUBSCRIBED),
            'total_count': row.total_count,
            'total_url': subscription_url(row.site_id),
        } for row in summary.site_rows),
    }


def _campaign_presentations(campaigns, *, admin_site, permissions):
    rows = []
    for campaign in campaigns:
        rows.append({
            'site_name': campaign.site_name,
            'subject': campaign.subject,
            'status': campaign.status,
            'target_count': campaign.target_count,
            'updated_at': _localtime_or_none(campaign.updated_at),
            'campaign_url': (
                _admin_url(admin_site, 'newsletter_campaign_change', args=(campaign.campaign_id,))
                if permissions.campaign_view_or_change else None
            ),
            'delivery_count': campaign.delivery_count,
            'delivery_url': (
                _admin_url(admin_site, 'newsletter_campaigndelivery_changelist', query={
                    'campaign__id__exact': campaign.campaign_id,
                })
                if campaign.delivery_count and permissions.delivery_view else None
            ),
            'pending_count': campaign.pending_count,
            'queued_count': campaign.queued_count,
            'sent_count': campaign.sent_count,
            'failed_count': campaign.failed_count,
            'skipped_count': campaign.skipped_count,
        })
    return tuple(rows)


def _delivery_presentations(summary, *, admin_site, selected_site_id):
    history_url = None
    if summary.total_count:
        query = {}
        if selected_site_id is not None:
            query['newsletter_site'] = selected_site_id
        history_url = _admin_url(admin_site, 'newsletter_campaigndelivery_changelist', query=query)
    return {
        'total_count': summary.total_count,
        'queued_count': summary.queued_count,
        'failed_count': summary.failed_count,
        'history_url': history_url,
        'campaign_rows': tuple({
            'site_name': row.site_name,
            'subject': row.subject,
            'queued_count': row.queued_count,
            'failed_count': row.failed_count,
            'updated_at': _localtime_or_none(row.updated_at),
            'delivery_url': _admin_url(admin_site, 'newsletter_campaigndelivery_changelist', query={
                'campaign__id__exact': row.campaign_id,
            }),
        } for row in summary.campaign_rows),
    }


def _readiness_presentations(summary: DashboardReadinessSummary, *, admin_site, permissions):
    return {
        'warnings': tuple({
            'site_name': warning.site_name,
            'reasons': tuple(READINESS_REASON_LABELS.get(reason, READINESS_REASON_LABELS['newsletter_configuration']) for reason in warning.reasons),
            'site_url': (
                _admin_url(admin_site, 'newsletter_newslettersite_change', args=(warning.site_id,))
                if permissions.site_view_or_change else None
            ),
        } for warning in summary.warnings),
        'delivery_disabled': summary.delivery_disabled,
        'ready': not summary.warnings and not summary.delivery_disabled,
    }


def newsletter_dashboard_view(request, *, admin_site):
    permissions = get_newsletter_dashboard_permissions(request, admin_site=admin_site)
    if not permissions.can_open_dashboard:
        raise PermissionDenied

    try:
        visible_sites = get_dashboard_visible_sites(request, admin_site, permissions)
    except DatabaseError:
        logger.exception('Newsletter dashboard visible-site resolution failed')
        return _unavailable_response(request, admin_site, permissions)

    site_choices = {site.pk: site for site in visible_sites}
    submitted_filter = FILTER_PARAMETER in request.GET
    filter_form = NewsletterDashboardFilterForm(
        request.GET if submitted_filter else None,
        visible_sites=visible_sites,
    )
    invalid_filter = submitted_filter and not filter_form.is_valid()
    if invalid_filter:
        # Invalid values deliberately use the same all-sites form and scope so the
        # response never confirms whether an unavailable site exists.
        filter_form = NewsletterDashboardFilterForm(visible_sites=visible_sites)
        selected_site = None
    else:
        selected_site = site_choices.get(filter_form.cleaned_data.get('site')) if submitted_filter else None

    selected_site_id = selected_site.pk if selected_site is not None else None
    scope_site_ids = [selected_site_id] if selected_site_id is not None else [site.pk for site in visible_sites]
    dashboard_url = _admin_url(admin_site, 'newsletter_dashboard')
    site_add_url = (
        _admin_url(admin_site, 'newsletter_newslettersite_add')
        if permissions.site_add else None
    )

    subscribers = {
        'permitted': permissions.subscription_view_or_change,
        'unavailable': False,
        'summary': None,
    }
    if permissions.subscription_view_or_change:
        try:
            summary = get_dashboard_subscriber_summary(
                permissions.subscription_admin.get_permission_scoped_queryset(request),
                scope_site_ids,
                visible_sites,
                all_sites=selected_site is None,
            )
            subscribers['summary'] = _subscriber_presentations(
                summary,
                admin_site=admin_site,
                selected_site_id=selected_site_id,
            )
        except DatabaseError:
            logger.exception('Newsletter dashboard subscriber summary failed')
            subscribers['unavailable'] = True

    campaigns = {
        'permitted': permissions.campaign_view_or_change,
        'unavailable': False,
        'rows': (),
    }
    if permissions.campaign_view_or_change:
        try:
            campaigns['rows'] = _campaign_presentations(
                get_dashboard_recent_campaigns(
                    permissions.campaign_admin.get_permission_scoped_queryset(request),
                    scope_site_ids,
                ),
                admin_site=admin_site,
                permissions=permissions,
            )
        except DatabaseError:
            logger.exception('Newsletter dashboard campaign summary failed')
            campaigns['unavailable'] = True

    deliveries = {
        'permitted': permissions.delivery_view,
        'unavailable': False,
        'summary': None,
    }
    if permissions.delivery_view:
        try:
            deliveries['summary'] = _delivery_presentations(
                get_dashboard_delivery_summary(
                    permissions.delivery_admin.get_permission_scoped_queryset(request),
                    scope_site_ids,
                ),
                admin_site=admin_site,
                selected_site_id=selected_site_id,
            )
        except DatabaseError:
            logger.exception('Newsletter dashboard delivery summary failed')
            deliveries['unavailable'] = True

    readiness = {
        'permitted': permissions.site_view_or_change,
        'unavailable': False,
        'has_sites': bool(visible_sites),
        'summary': None,
    }
    if permissions.site_view_or_change:
        try:
            readiness_sites = [selected_site] if selected_site is not None else visible_sites
            readiness['summary'] = _readiness_presentations(
                get_dashboard_readiness_summary(readiness_sites),
                admin_site=admin_site,
                permissions=permissions,
            )
        except DatabaseError:
            logger.exception('Newsletter dashboard readiness summary failed')
            readiness['unavailable'] = True

    context = _dashboard_context(
        request,
        admin_site,
        permissions=permissions,
        filter_form=filter_form,
        current_scope=selected_site.name if selected_site is not None else _('All websites'),
        show_filter_reset=bool(invalid_filter or selected_site is not None),
        invalid_filter=invalid_filter,
        dashboard_url=dashboard_url,
        site_add_url=site_add_url,
        visible_sites=visible_sites,
        has_visible_sites=bool(visible_sites),
        no_sites_message=(
            _('No newsletter websites are configured.')
            if permissions.site_view_or_change
            else _('No newsletter data is available in your permitted scope.')
        ),
        filter_warning=_('This website is no longer available in your permitted newsletter scope.'),
        global_delivery_warning=(
            _('Newsletter delivery is disabled in the current configuration.')
            if readiness['summary'] and readiness['summary']['delivery_disabled'] else None
        ),
        subscribers=subscribers,
        campaigns=campaigns,
        deliveries=deliveries,
        readiness=readiness,
    )
    return _robots_response(render(request, 'admin/newsletter/dashboard.html', context))
