from django.conf import settings
from django.http import Http404, HttpResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.translation import gettext as _

from apps.core.sites import get_site_definition, get_site_template_name
from .abuse import create_challenge, create_form_token, is_verified_human
from .forms import SubscriptionForm
from .rate_limits import record_allowed_attempt
from .selectors import get_newsletter_site_for_request
from .services import NewsletterConfigurationError, confirm_subscription, subscribe, unsubscribe


RESULT_STATES = {
    'check-email', 'subscribed', 'cooldown', 'confirmed', 'already-confirmed',
    'unsubscribed', 'already-unsubscribed', 'expired', 'unavailable',
}

PUBLIC_HOME_URL_NAMES = {
    'primary_site': 'primary_site:home',
    'product_site': 'product_site:home',
}


def _public_path(site, route, *, token=None):
    if site.site_slug == 'primary_site':
        suffix = f'{token}/' if token else ''
        return f'/newsletter/{route}/{suffix}'
    kwargs = {'site_slug': site.site_slug}
    if token is not None:
        kwargs['token'] = token
    return reverse(f'newsletter:{route}', kwargs=kwargs)


def _legacy_primary_redirect(request, site, route, *, token=None):
    if site.site_slug != 'primary_site' or not request.path_info.startswith(tuple(f'/{code}/' for code, _ in settings.LANGUAGES)):
        return None
    location = _public_path(site, route, token=token)
    query = request.META.get('QUERY_STRING')
    if query:
        location = f'{location}?{query}'
    response = HttpResponse(status=308)
    response['Location'] = location
    return response


def _site_template(site, key):
    site_definition = get_site_definition(site.site_slug)
    if site_definition is None:
        return f'newsletter/public/{key}.html'
    return get_site_template_name(site_definition, f'newsletter/{key}.html')


def _base_context(request, site, *, result=None, form=None):
    home_url_name = PUBLIC_HOME_URL_NAMES.get(site.site_slug)
    home_url = (
        request.build_absolute_uri(reverse(home_url_name))
        if home_url_name
        else site.home_url
    )
    return {
        'site': site,
        'result': result,
        'form': form,
        'subscribe_url': _public_path(site, 'subscribe'),
        'privacy_url': site.privacy_url,
        'home_url': home_url,
    }


def _render_public(request, template_name, context, status=200):
    response = render(request, template_name, context, status=status)
    response['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
    response['Cache-Control'] = 'no-store'
    response['Referrer-Policy'] = 'same-origin'
    return response


def _redirect_public_result(site, result):
    response = redirect(
        f'{_public_path(site, "subscribe")}?result={result}'
    )
    response['X-Robots-Tag'] = 'noindex, nofollow, noarchive'
    response['Cache-Control'] = 'no-store'
    response['Referrer-Policy'] = 'same-origin'
    return response


def _get_site_or_404(site_slug, request):
    site = get_newsletter_site_for_request(site_slug, request.get_host(), active_only=False)
    if site is None:
        raise Http404
    return site


def _result_state(value):
    return value if value in RESULT_STATES else None


def subscribe_view(request, site_slug):
    site = _get_site_or_404(site_slug, request)
    legacy = _legacy_primary_redirect(request, site, 'subscribe')
    if legacy:
        return legacy
    result = _result_state(request.GET.get('result'))
    available = site.is_active and settings.NEWSLETTER_DELIVERY_ENABLED
    if not available and result not in {'cooldown'}:
        result = 'unavailable'

    if request.method == 'GET':
        form = SubscriptionForm(initial={'form_token': create_form_token()}) if available and not result else None
        if result:
            return _render_public(request, _site_template(site, 'result'), _base_context(request, site, result=result))
        return _render_public(request, _site_template(site, 'subscribe'), _base_context(request, site, form=form))

    if not available:
        return _render_public(request, _site_template(site, 'result'), _base_context(request, site, result='unavailable'))
    form = SubscriptionForm(request.POST)
    if not form.is_valid():
        return _render_public(request, _site_template(site, 'subscribe'), _base_context(request, site, form=form), status=400)
    if form.cleaned_data.get('company'):
        return _redirect_public_result(site, 'cooldown')
    if not is_verified_human(
        form_token=form.cleaned_data['form_token'],
        verification_token=form.cleaned_data['verification_token'],
        answer=form.cleaned_data['verification_answer'],
    ):
        return _render_challenge(request, site, failed=bool(form.cleaned_data['verification_token']))
    if not record_allowed_attempt(site, request, form.cleaned_data['email']):
        return _redirect_public_result(site, 'cooldown')
    try:
        outcome = subscribe(site, form.cleaned_data['email'], request_context={'request': request})
    except NewsletterConfigurationError:
        return _render_public(request, _site_template(site, 'result'), _base_context(request, site, result='unavailable'))
    return _redirect_public_result(site, outcome.code)


def _render_challenge(request, site, *, failed):
    form_token, challenge = create_challenge()
    data = request.POST.copy()
    data['form_token'] = form_token
    data['verification_token'] = challenge.token
    data['verification_answer'] = ''
    form = SubscriptionForm(data)
    if failed:
        form.add_error('verification_answer', _('That verification was not completed. Please try again.'))
    context = _base_context(request, site, form=form)
    context['verification_question'] = challenge.question
    return _render_public(request, _site_template(site, 'subscribe'), context)


def confirm_view(request, site_slug, token):
    site = _get_site_or_404(site_slug, request)
    legacy = _legacy_primary_redirect(request, site, 'confirm', token=token)
    if legacy:
        return legacy
    outcome = confirm_subscription(site, token)
    return _render_public(
        request,
        _site_template(site, 'result'),
        _base_context(request, site, result=outcome.code),
    )


def unsubscribe_view(request, site_slug, token):
    site = _get_site_or_404(site_slug, request)
    legacy = _legacy_primary_redirect(request, site, 'unsubscribe', token=token)
    if legacy:
        return legacy
    outcome = unsubscribe(site, token)
    return _render_public(
        request,
        _site_template(site, 'result'),
        _base_context(request, site, result=outcome.code),
    )
