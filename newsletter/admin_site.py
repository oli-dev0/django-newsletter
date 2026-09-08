from django.apps import apps
from django.urls import path, reverse
from django.utils.translation import gettext_lazy as _


class NewsletterDashboardAdminSiteMixin:
    """Add the private Newsletter dashboard to the host AdminSite."""

    newsletter_app_label = 'newsletter'

    def index(self, request, extra_context=None):
        from .admin_views import get_newsletter_attention_items

        context = dict(extra_context or {})
        context['newsletter_attention'] = get_newsletter_attention_items(
            request,
            admin_site=self,
        )
        return super().index(request, extra_context=context)

    def get_app_list(self, request, app_label=None):
        app_list = super().get_app_list(request, app_label)
        if app_label not in (None, self.newsletter_app_label):
            return app_list

        # Keep AdminSite construction import-safe; newsletter models are loaded per request.
        from .admin_views import get_newsletter_dashboard_permissions

        permissions = get_newsletter_dashboard_permissions(request, admin_site=self)
        if not permissions.can_open_dashboard:
            return app_list

        dashboard_link = {
            'name': _('Dashboard'),
            'object_name': 'Dashboard',
            'perms': {'add': False, 'change': False, 'delete': False, 'view': True},
            'admin_url': reverse(f'{self.name}:newsletter_dashboard'),
            'add_url': None,
        }
        for app in app_list:
            if app['app_label'] == self.newsletter_app_label:
                app['models'].insert(0, dashboard_link)
                return app_list

        newsletter_app = apps.get_app_config(self.newsletter_app_label)
        app_list.append({
            'name': newsletter_app.verbose_name,
            'app_label': newsletter_app.label,
            'app_url': reverse(f'{self.name}:app_list', args=(newsletter_app.label,)),
            'has_module_perms': True,
            'models': [dashboard_link],
        })
        return app_list

    def get_urls(self):
        custom_urls = [
            path(
                'newsletter/dashboard/',
                self.admin_view(self.newsletter_dashboard_view),
                name='newsletter_dashboard',
            ),
        ]
        return custom_urls + super().get_urls()

    def newsletter_dashboard_view(self, request):
        from .admin_views import newsletter_dashboard_view

        return newsletter_dashboard_view(request, admin_site=self)
