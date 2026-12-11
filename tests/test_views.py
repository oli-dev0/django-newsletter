import re
import time

from django.core.signing import dumps
from django.test import Client, TestCase, override_settings
from django.utils import translation

from post_office.models import Email

from apps.newsletter.abuse import FORM_TOKEN_SALT
from apps.newsletter.models import NewsletterSite, Subscription
from apps.newsletter.services import subscribe
from apps.newsletter.tokens import make_confirmation_token


def human_post(email, **extra):
    """Form data as a person sends it: the page was opened a minute before submitting."""
    token = dumps({'nonce': 'test-nonce', 'issued_at': int(time.time()) - 60}, salt=FORM_TOKEN_SALT)
    return {'email': email, 'form_token': token, **extra}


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
    STORAGES={
        'default': {'BACKEND': 'django.core.files.storage.FileSystemStorage'},
        'staticfiles': {'BACKEND': 'django.contrib.staticfiles.storage.StaticFilesStorage'},
    },
)
class NewsletterViewTests(TestCase):
    def setUp(self):
        self.site = NewsletterSite.objects.create(
            site_slug='product_site',
            name='Product Site',
            domain='product.localhost',
            sender_name='Product Site',
            sender_email='newsletter@example.com',
            public_description='Product updates.',
            home_url='http://product.localhost/',
            privacy_url='http://product.localhost/legal/',
            email_header_text='Product Site',
            is_active=True,
        )

    def test_subscribe_page_and_post_use_generic_safe_states(self):
        response = self.client.get('/en/newsletter/product_site/subscribe/', HTTP_HOST='product.localhost')
        self.assertEqual(response.status_code, 200)
        self.assertTemplateUsed(response, 'product_site/newsletter/subscribe.html')
        self.assertTemplateUsed(response, 'product_site/base.html')
        self.assertContains(response, 'for="id_email"')
        self.assertContains(response, 'autocomplete="email"')
        self.assertContains(response, 'product_site/js/site.js', html=False)
        self.assertNotContains(response, 'analytics.example.com')
        self.assertNotContains(response, 'aria-invalid="true"')
        self.assertEqual(response['X-Robots-Tag'], 'noindex, nofollow, noarchive')
        self.assertEqual(response['Cache-Control'], 'no-store')
        self.assertEqual(response['Referrer-Policy'], 'same-origin')
        response = self.client.post(
            '/en/newsletter/product_site/subscribe/',
            human_post('person@example.com'),
            HTTP_HOST='product.localhost',
        )
        self.assertRedirects(response, '/en/newsletter/product_site/subscribe/?result=check-email')
        result = self.client.get(response.url, HTTP_HOST='product.localhost')
        self.assertTemplateUsed(result, 'product_site/newsletter/result.html')
        self.assertTemplateUsed(result, 'product_site/base.html')
        self.assertNotContains(result, 'person@example.com')
        self.assertContains(result, 'product_site/js/site.js', html=False)
        self.assertNotContains(result, 'analytics.example.com')

    def test_registered_websites_use_site_owned_newsletter_templates(self):
        cases = (
            ('primary_site', 'Primary', 'testserver', '/newsletter/subscribe/', 'primary_site/newsletter/subscribe.html'),
            ('secondary_site', 'Secondary Site', 'secondary.localhost', '/en/newsletter/secondary_site/subscribe/', 'secondary_site/newsletter/subscribe.html'),
        )
        for site_slug, name, host, path, template_name in cases:
            with self.subTest(site_slug=site_slug):
                NewsletterSite.objects.create(
                    site_slug=site_slug,
                    name=name,
                    domain=host,
                    sender_name=name,
                    sender_email=f'{site_slug}@example.com',
                    home_url=f'http://{host}/',
                    privacy_url=f'http://{host}/privacy/',
                    email_header_text=name,
                    is_active=True,
                )

                response = self.client.get(path, HTTP_HOST=host)

                self.assertEqual(response.status_code, 200)
                self.assertTemplateUsed(response, template_name)

    def test_newsletter_home_links_keep_the_current_language(self):
        response = self.client.get(
            '/es/newsletter/product_site/subscribe/?result=check-email',
            HTTP_HOST='product.localhost',
        )

        self.assertContains(
            response,
            'href="http://product.localhost/es/"',
            html=False,
        )

    def test_invalid_email_is_rendered_next_to_the_field(self):
        csrf_client = Client(enforce_csrf_checks=True)
        page = csrf_client.get(
            '/en/newsletter/product_site/subscribe/',
            HTTP_HOST='product.localhost:8000',
        )
        response = csrf_client.post(
            '/en/newsletter/product_site/subscribe/',
            {
                'email': 'not-an-email',
                'csrfmiddlewaretoken': page.cookies['csrftoken'].value,
            },
            HTTP_HOST='product.localhost:8000',
            HTTP_ORIGIN='http://product.localhost:8000',
        )
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, 'Enter a valid email address.', status_code=400)
        self.assertContains(response, 'aria-invalid="true"', status_code=400)
        self.assertEqual(response['Referrer-Policy'], 'same-origin')
        self.assertContains(
            response,
            'aria-describedby="email-error"',
            status_code=400,
        )

    def test_serbian_newsletter_form_uses_the_app_owned_latin_catalog(self):
        with translation.override('sr'):
            response = self.client.get(
                '/sr/newsletter/product_site/subscribe/',
                HTTP_HOST='product.localhost',
            )

        self.assertContains(response, 'Adresa e-pošte')
        self.assertNotContains(response, 'Адреса е-поште')

        invalid_response = self.client.post(
            '/sr/newsletter/product_site/subscribe/',
            {'email': 'not-an-email'},
            HTTP_HOST='product.localhost',
        )
        self.assertEqual(invalid_response.status_code, 400)
        self.assertContains(invalid_response, 'Unesite ispravnu imejl adresu.', status_code=400)
        self.assertNotContains(invalid_response, 'Введите правильный адрес электронной почты.', status_code=400)

    @override_settings(
        NEWSLETTER_SUBSCRIBE_EMAIL_LIMIT=1,
        NEWSLETTER_SUBSCRIBE_IP_LIMIT=10,
    )
    def test_subscription_rate_limit_records_only_allowed_attempts(self):
        first = self.client.post(
            '/en/newsletter/product_site/subscribe/',
            human_post('person@example.com'),
            HTTP_HOST='product.localhost',
        )
        second = self.client.post(
            '/en/newsletter/product_site/subscribe/',
            human_post('person@example.com'),
            HTTP_HOST='product.localhost',
        )

        self.assertRedirects(
            first,
            '/en/newsletter/product_site/subscribe/?result=check-email',
        )
        self.assertRedirects(
            second,
            '/en/newsletter/product_site/subscribe/?result=cooldown',
        )
        self.assertEqual(self.site.subscription_attempts.count(), 1)
        attempt = self.site.subscription_attempts.get()
        self.assertRegex(attempt.email_hash, r'^[0-9a-f]+$')
        self.assertRegex(attempt.client_ip_hash, r'^[0-9a-f]+$')
        self.assertNotIn('person@example.com', attempt.email_hash)
        self.assertNotIn('127.0.0.1', attempt.client_ip_hash)

    def test_honeypot_submission_has_no_persistent_or_email_side_effect(self):
        response = self.client.post(
            '/en/newsletter/product_site/subscribe/',
            human_post('person@example.com', company='Automated submission'),
            HTTP_HOST='product.localhost',
        )

        self.assertRedirects(
            response,
            '/en/newsletter/product_site/subscribe/?result=cooldown',
        )
        self.assertEqual(Subscription.objects.count(), 0)
        self.assertEqual(self.site.subscription_attempts.count(), 0)
        self.assertEqual(Email.objects.count(), 0)

    def test_rushed_or_tokenless_submission_must_answer_the_sum_before_any_email(self):
        url = '/en/newsletter/product_site/subscribe/'
        challenge = self.client.post(url, {'email': 'person@example.com'}, HTTP_HOST='product.localhost')

        self.assertEqual(challenge.status_code, 200)
        self.assertContains(challenge, 'name="verification_answer"')
        self.assertEqual(Subscription.objects.count(), 0)
        self.assertEqual(Email.objects.count(), 0)

        first, second = map(int, re.match(r'(\d+) \+ (\d+)', challenge.context['verification_question']).groups())
        form = challenge.context['form']
        answer = {
            'email': 'person@example.com',
            'form_token': form['form_token'].value(),
            'verification_token': form['verification_token'].value(),
        }
        wrong = self.client.post(url, {**answer, 'verification_answer': first + second + 1}, HTTP_HOST='product.localhost')
        self.assertContains(wrong, 'That verification was not completed.')
        self.assertEqual(Email.objects.count(), 0)

        right = self.client.post(url, {**answer, 'verification_answer': first + second}, HTTP_HOST='product.localhost')
        self.assertRedirects(right, f'{url}?result=check-email')
        self.assertEqual(Email.objects.count(), 1)

    def test_inactive_site_never_renders_or_processes_a_subscription_form(self):
        self.site.is_active = False
        self.site.save(update_fields=['is_active', 'updated_at'])

        get_response = self.client.get(
            '/en/newsletter/product_site/subscribe/',
            HTTP_HOST='product.localhost',
        )
        post_response = self.client.post(
            '/en/newsletter/product_site/subscribe/',
            {'email': 'person@example.com'},
            HTTP_HOST='product.localhost',
        )

        self.assertEqual(get_response.status_code, 200)
        self.assertContains(get_response, 'This link is unavailable')
        self.assertNotContains(get_response, 'name="email"')
        self.assertEqual(post_response.status_code, 200)
        self.assertContains(post_response, 'This link is unavailable')
        self.assertEqual(Subscription.objects.count(), 0)
        self.assertEqual(Email.objects.count(), 0)

    def test_subscription_post_requires_a_valid_csrf_token(self):
        csrf_client = Client(enforce_csrf_checks=True)
        page = csrf_client.get(
            '/en/newsletter/product_site/subscribe/',
            HTTP_HOST='product.localhost',
        )

        rejected = csrf_client.post(
            '/en/newsletter/product_site/subscribe/',
            {'email': 'person@example.com'},
            HTTP_HOST='product.localhost',
        )
        accepted = csrf_client.post(
            '/en/newsletter/product_site/subscribe/',
            human_post('person@example.com', csrfmiddlewaretoken=page.cookies['csrftoken'].value),
            HTTP_HOST='product.localhost',
        )

        self.assertEqual(rejected.status_code, 403)
        self.assertEqual(accepted.status_code, 302)

    def test_site_host_mismatch_is_not_redirected(self):
        response = self.client.get('/en/newsletter/product_site/subscribe/', HTTP_HOST='secondary.localhost')
        self.assertEqual(response.status_code, 404)

    @override_settings(LANGUAGE_CODE='nl')
    def test_public_confirmation_page_uses_the_active_locale(self):
        subscription = subscribe(self.site, 'person@example.com').subscription
        token = make_confirmation_token(self.site.site_slug, subscription.public_id, 1)
        with translation.override('nl'):
            response = self.client.get(
                f'/nl/newsletter/product_site/confirm/{token}/', HTTP_HOST='product.localhost'
            )
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, 'Abonnement bevestigd')
        self.assertEqual(Subscription.objects.get(pk=subscription.pk).status, Subscription.Status.ACTIVE)
