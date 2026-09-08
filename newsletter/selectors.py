import re
from dataclasses import dataclass

from django.conf import settings
from django.db.models import Count, Q
from django.core.exceptions import ValidationError
from django.utils import timezone
from django.utils.translation import gettext as _

from apps.core.sites import get_site_definition, normalize_host

from .email_rendering import get_template_availability
from .models import Campaign, CampaignDelivery, NewsletterImage, NewsletterSite, Subscription


RECENT_CAMPAIGN_LIMIT = 10
ATTENTION_CAMPAIGN_LIMIT = 5


@dataclass(frozen=True)
class NewsletterDashboardPermissions:
    site_admin: object | None
    subscription_admin: object | None
    campaign_admin: object | None
    delivery_admin: object | None
    site_view_or_change: bool
    site_add: bool
    subscription_view_or_change: bool
    campaign_view_or_change: bool
    delivery_view: bool

    @property
    def can_open_dashboard(self):
        return any((
            self.site_view_or_change,
            self.site_add,
            self.subscription_view_or_change,
            self.campaign_view_or_change,
            self.delivery_view,
        ))


@dataclass(frozen=True)
class DashboardSubscriberSiteSummary:
    site_id: int
    site_name: str
    active_count: int
    pending_count: int
    unsubscribed_count: int
    total_count: int


@dataclass(frozen=True)
class DashboardSubscriberSummary:
    active_count: int
    pending_count: int
    unsubscribed_count: int
    total_count: int
    site_rows: tuple[DashboardSubscriberSiteSummary, ...]


@dataclass(frozen=True)
class DashboardCampaignSummary:
    campaign_id: int
    site_id: int
    site_name: str
    subject: str
    status: str
    target_count: int | None
    updated_at: object | None
    delivery_count: int
    pending_count: int
    queued_count: int
    sent_count: int
    failed_count: int
    skipped_count: int


@dataclass(frozen=True)
class DashboardDeliveryCampaignSummary:
    campaign_id: int
    site_id: int
    site_name: str
    subject: str
    queued_count: int
    failed_count: int
    updated_at: object | None


@dataclass(frozen=True)
class DashboardDeliverySummary:
    total_count: int
    queued_count: int
    failed_count: int
    campaign_rows: tuple[DashboardDeliveryCampaignSummary, ...]


@dataclass(frozen=True)
class DashboardReadinessWarning:
    site_id: int
    site_name: str
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class DashboardReadinessSummary:
    warnings: tuple[DashboardReadinessWarning, ...]
    delivery_disabled: bool


def get_newsletter_site_for_request(site_slug, request_host, *, active_only=True):
    site = NewsletterSite.objects.filter(site_slug=site_slug).first()
    if site is None:
        return None
    site_definition = get_site_definition(site_slug)
    if site_definition is None or normalize_host(request_host) not in site_definition.hosts:
        return None
    if active_only and (not site.is_active or not settings.NEWSLETTER_DELIVERY_ENABLED):
        return None
    return site


def get_active_newsletter_site_for_home(site_slug):
    return NewsletterSite.objects.filter(site_slug=site_slug, is_active=True).first()


def get_subscription_for_token(site, public_id):
    return Subscription.objects.filter(newsletter_site=site, public_id=public_id).first()


def get_active_subscriber_count(campaign_or_site):
    if isinstance(campaign_or_site, Campaign):
        return Subscription.objects.filter(newsletter_site=campaign_or_site.newsletter_site, status=Subscription.Status.ACTIVE).count()
    return Subscription.objects.filter(newsletter_site=campaign_or_site, status=Subscription.Status.ACTIVE).count()


def get_campaigns_with_delivery_counts(queryset=None, *, site_ids=None, ordering=None, limit=None):
    queryset = queryset if queryset is not None else Campaign.objects.all()
    if site_ids is not None:
        queryset = queryset.filter(newsletter_site_id__in=site_ids)
    queryset = queryset.annotate(
        delivery_count=Count('deliveries'),
        pending_count=Count('deliveries', filter=Q(deliveries__status=CampaignDelivery.Status.PENDING)),
        queued_count=Count('deliveries', filter=Q(deliveries__status=CampaignDelivery.Status.QUEUED)),
        sent_count=Count('deliveries', filter=Q(deliveries__status=CampaignDelivery.Status.SENT)),
        failed_count=Count('deliveries', filter=Q(deliveries__status=CampaignDelivery.Status.FAILED)),
        skipped_count=Count('deliveries', filter=Q(deliveries__status=CampaignDelivery.Status.SKIPPED_UNSUBSCRIBED)),
    ).select_related('newsletter_site')
    if ordering is not None:
        queryset = queryset.order_by(*ordering)
    if limit is not None:
        queryset = queryset[:limit]
    return queryset


def get_campaign_with_delivery_counts(campaign_id):
    return get_campaigns_with_delivery_counts().filter(pk=campaign_id).first()


def get_campaign_deliveries(campaign, status=None):
    deliveries = campaign.deliveries.select_related('subscription', 'post_office_email').order_by('pk')
    if status:
        deliveries = deliveries.filter(status=status)
    return deliveries


def get_due_campaigns(now=None):
    now = now or timezone.now()
    return Campaign.objects.filter(
        Q(status=Campaign.Status.QUEUED) | Q(status=Campaign.Status.SCHEDULED, scheduled_for__lte=now)
    ).select_related('newsletter_site').order_by('send_requested_at', 'pk')


def get_retryable_failed_deliveries(campaign):
    return campaign.deliveries.filter(status=CampaignDelivery.Status.FAILED).select_related('subscription', 'post_office_email')


def get_dashboard_visible_sites(request, admin_site, permissions):
    if permissions.site_view_or_change:
        return list(permissions.site_admin.get_permission_scoped_queryset(request).order_by('name', 'pk'))

    derived_sites = {}
    if permissions.subscription_view_or_change:
        subscription_queryset = permissions.subscription_admin.get_permission_scoped_queryset(request)
        for row in subscription_queryset.order_by().values(
            'newsletter_site_id',
            'newsletter_site__name',
        ).distinct():
            derived_sites[row['newsletter_site_id']] = NewsletterSite(
                pk=row['newsletter_site_id'],
                name=row['newsletter_site__name'],
            )
    if permissions.campaign_view_or_change:
        campaign_queryset = permissions.campaign_admin.get_permission_scoped_queryset(request)
        for row in campaign_queryset.order_by().values(
            'newsletter_site_id',
            'newsletter_site__name',
        ).distinct():
            derived_sites[row['newsletter_site_id']] = NewsletterSite(
                pk=row['newsletter_site_id'],
                name=row['newsletter_site__name'],
            )
    if permissions.delivery_view:
        delivery_queryset = permissions.delivery_admin.get_permission_scoped_queryset(request)
        for row in delivery_queryset.order_by().values(
            'campaign__newsletter_site_id',
            'campaign__newsletter_site__name',
        ).distinct():
            derived_sites[row['campaign__newsletter_site_id']] = NewsletterSite(
                pk=row['campaign__newsletter_site_id'],
                name=row['campaign__newsletter_site__name'],
            )
    return sorted(derived_sites.values(), key=lambda site: (site.name, site.pk))


def get_dashboard_subscriber_summary(queryset, site_ids, visible_sites, *, all_sites):
    if not site_ids:
        return DashboardSubscriberSummary(0, 0, 0, 0, ())

    counts = {}
    for row in queryset.filter(
        newsletter_site_id__in=site_ids,
    ).order_by().values(
        'newsletter_site_id',
        'status',
    ).annotate(
        count=Count('pk'),
    ):
        counts[(row['newsletter_site_id'], row['status'])] = row['count']

    def count_for(status):
        return sum(counts.get((site_id, status), 0) for site_id in site_ids)

    active_count = count_for(Subscription.Status.ACTIVE)
    pending_count = count_for(Subscription.Status.PENDING)
    unsubscribed_count = count_for(Subscription.Status.UNSUBSCRIBED)
    total_count = sum(counts.values())
    site_rows = ()
    if all_sites:
        site_rows = tuple(
            DashboardSubscriberSiteSummary(
                site_id=site.pk,
                site_name=site.name,
                active_count=counts.get((site.pk, Subscription.Status.ACTIVE), 0),
                pending_count=counts.get((site.pk, Subscription.Status.PENDING), 0),
                unsubscribed_count=counts.get((site.pk, Subscription.Status.UNSUBSCRIBED), 0),
                total_count=sum(counts.get((site.pk, status), 0) for status in Subscription.Status.values),
            )
            for site in visible_sites
        )
    return DashboardSubscriberSummary(
        active_count=active_count,
        pending_count=pending_count,
        unsubscribed_count=unsubscribed_count,
        total_count=total_count,
        site_rows=site_rows,
    )


def _safe_campaign_status(campaign):
    status = campaign.status
    known_statuses = {value for value, _label in Campaign.Status.choices}
    if status in known_statuses:
        return campaign.get_status_display()
    readable_status = re.sub(r'[_-]+', ' ', str(status or '')).strip()
    readable_status = re.sub(r'\s+', ' ', readable_status)
    return readable_status.capitalize() if readable_status else _('Unknown')


def get_dashboard_recent_campaigns(queryset, site_ids, *, limit=RECENT_CAMPAIGN_LIMIT):
    if not site_ids:
        return ()
    campaigns = get_campaigns_with_delivery_counts(
        queryset,
        site_ids=site_ids,
        ordering=('-updated_at', '-pk'),
        limit=limit,
    )
    return tuple(
        DashboardCampaignSummary(
            campaign_id=campaign.pk,
            site_id=campaign.newsletter_site_id,
            site_name=campaign.newsletter_site.name,
            subject=campaign.subject,
            status=_safe_campaign_status(campaign),
            target_count=campaign.target_count,
            updated_at=campaign.updated_at,
            delivery_count=campaign.delivery_count,
            pending_count=campaign.pending_count,
            queued_count=campaign.queued_count,
            sent_count=campaign.sent_count,
            failed_count=campaign.failed_count,
            skipped_count=campaign.skipped_count,
        )
        for campaign in campaigns
    )


def get_dashboard_delivery_summary(queryset, site_ids, *, limit=ATTENTION_CAMPAIGN_LIMIT):
    if not site_ids:
        return DashboardDeliverySummary(0, 0, 0, ())
    scoped_queryset = queryset.filter(campaign__newsletter_site_id__in=site_ids)
    totals = scoped_queryset.aggregate(
        total_count=Count('pk'),
        queued_count=Count('pk', filter=Q(status=CampaignDelivery.Status.QUEUED)),
        failed_count=Count('pk', filter=Q(status=CampaignDelivery.Status.FAILED)),
    )
    campaign_rows = tuple(
        DashboardDeliveryCampaignSummary(
            campaign_id=row['campaign_id'],
            site_id=row['campaign__newsletter_site_id'],
            site_name=row['campaign__newsletter_site__name'],
            subject=row['campaign__subject'],
            queued_count=row['queued_count'],
            failed_count=row['failed_count'],
            updated_at=row['campaign__updated_at'],
        )
        for row in scoped_queryset.values(
            'campaign_id',
            'campaign__newsletter_site_id',
            'campaign__newsletter_site__name',
            'campaign__subject',
            'campaign__updated_at',
        ).annotate(
            queued_count=Count('pk', filter=Q(status=CampaignDelivery.Status.QUEUED)),
            failed_count=Count('pk', filter=Q(status=CampaignDelivery.Status.FAILED)),
        ).filter(
            Q(queued_count__gt=0) | Q(failed_count__gt=0),
        ).order_by('-campaign__updated_at', '-campaign_id')[:limit]
    )
    return DashboardDeliverySummary(
        total_count=totals['total_count'],
        queued_count=totals['queued_count'],
        failed_count=totals['failed_count'],
        campaign_rows=campaign_rows,
    )


def get_dashboard_readiness_summary(sites):
    field_categories = {
        'site_slug': 'public_configuration',
        'domain': 'public_configuration',
        'home_url': 'public_configuration',
        'privacy_url': 'public_configuration',
        'sender_email': 'sender_configuration',
        'email_logo_alt': 'email_branding',
        'email_header_text': 'email_branding',
    }
    warnings = []
    for site in sites:
        if not site.is_active:
            warnings.append(DashboardReadinessWarning(site.pk, site.name, ('inactive',)))
            continue
        reason_codes = set()
        try:
            site.clean()
        except ValidationError as error:
            for field_name in getattr(error, 'message_dict', {}):
                reason_codes.add(field_categories.get(field_name, 'newsletter_configuration'))
        template_status = get_template_availability(site)
        if not template_status.available:
            reason_codes.add('email_template')
        if reason_codes:
            warnings.append(DashboardReadinessWarning(
                site.pk,
                site.name,
                tuple(sorted(reason_codes)),
            ))
    return DashboardReadinessSummary(
        warnings=tuple(warnings),
        delivery_disabled=not settings.NEWSLETTER_DELIVERY_ENABLED,
    )


def _admin_for(admin_site, model):
    return admin_site._registry.get(model)


def get_permission_scoped_campaigns(request, admin_site):
    campaign_admin = _admin_for(admin_site, Campaign)
    if campaign_admin is None or not campaign_admin.has_view_or_change_permission(request):
        return Campaign.objects.none()
    return campaign_admin.get_permission_scoped_queryset(request)


def get_permission_scoped_sites(request, admin_site):
    site_admin = _admin_for(admin_site, NewsletterSite)
    if site_admin is None or not site_admin.has_view_or_change_permission(request):
        return NewsletterSite.objects.none()
    return site_admin.get_permission_scoped_queryset(request)


def get_permission_scoped_newsletter_images(request, admin_site, *, include_deleted=True):
    visible_campaigns = get_permission_scoped_campaigns(request, admin_site)
    visible_sites = get_permission_scoped_sites(request, admin_site)
    queryset = NewsletterImage.objects.filter(
        Q(newsletter_site_id__in=visible_sites.values('pk'))
        | Q(campaigns__in=visible_campaigns)
    ).distinct()
    if not include_deleted:
        queryset = queryset.filter(file__gt='')
    return queryset


def get_newsletter_image_changelist_queryset(request, admin_site, *, include_deleted=True):
    visible_campaigns = get_permission_scoped_campaigns(request, admin_site)
    return get_permission_scoped_newsletter_images(
        request,
        admin_site,
        include_deleted=include_deleted,
    ).annotate(
        campaign_usage_count=Count(
            'campaigns',
            filter=Q(campaigns__in=visible_campaigns),
        ),
    ).select_related('newsletter_site')


def get_newsletter_image_for_request(request, admin_site, image_id):
    return get_permission_scoped_newsletter_images(request, admin_site).filter(pk=image_id).first()


def get_newsletter_image_campaign_usage(image, request, admin_site):
    return get_permission_scoped_campaigns(request, admin_site).filter(
        featured_image=image,
    ).select_related('newsletter_site').order_by('newsletter_site__name', 'subject', 'pk')


def newsletter_image_has_hidden_campaign_usage(image, request, admin_site):
    visible_usage = get_newsletter_image_campaign_usage(image, request, admin_site)
    return image.campaigns.exclude(pk__in=visible_usage.values('pk')).exists()


def can_mutate_newsletter_image(image, request, admin_site):
    campaign_admin = _admin_for(admin_site, Campaign)
    if campaign_admin is None or not campaign_admin.has_change_permission(request):
        return False
    if not get_permission_scoped_newsletter_images(request, admin_site).filter(pk=image.pk).exists():
        return False
    return not newsletter_image_has_hidden_campaign_usage(image, request, admin_site)
