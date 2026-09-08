from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.contrib.messages import get_messages
from django.contrib.messages.storage.fallback import FallbackStorage
from django.http import HttpResponseRedirect
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from PIL import Image

from apps.newsletter.email_rendering import build_rendering_snapshot, render_campaign_email
from apps.newsletter.admin import CampaignAdmin, NewsletterImageAdmin
from apps.newsletter.forms import CampaignAdminForm
from apps.newsletter.image_services import (
    create_newsletter_image,
    delete_newsletter_image_file,
    NewsletterImageStorageError,
    prepare_newsletter_image,
    replace_newsletter_image,
    assign_campaign_feature_image,
)
from apps.newsletter.models import Campaign, NewsletterImage, NewsletterSite


def image_upload(*, image_format='PNG', size=(1600, 900), color='white', name='source.png'):
    output = BytesIO()
    mode = 'RGBA' if image_format in {'PNG', 'WEBP'} and len(color) == 4 else 'RGB'
    Image.new(mode, size, color).save(output, format=image_format)
    return SimpleUploadedFile(name, output.getvalue(), content_type=f'image/{image_format.lower()}')


@override_settings(DEBUG=True, MEDIA_URL='/media/')
class NewsletterImageServiceTests(TestCase):
    def make_site(self, slug='product_site'):
        return NewsletterSite.objects.create(
            site_slug=slug,
            name=slug.replace('_', ' ').title(),
            domain=f'{slug}.localhost',
            sender_name='Newsletter sender',
            sender_email='newsletter@example.com',
            home_url=f'http://{slug}.localhost/',
            privacy_url=f'http://{slug}.localhost/privacy/',
            email_header_text='Newsletter',
            is_active=True,
        )

    def make_campaign(self, site):
        return Campaign.objects.create(
            newsletter_site=site,
            subject='Image update',
            html_content='<p>Campaign content.</p>',
            text_content='Campaign content.',
        )

    def test_prepare_accepts_formats_and_keeps_small_images_without_upscaling(self):
        for image_format, suffix in (('JPEG', 'jpg'), ('PNG', 'png'), ('WEBP', 'webp')):
            with self.subTest(image_format=image_format):
                prepared = prepare_newsletter_image(
                    image_upload(image_format=image_format, size=(320, 180), name=f'holiday.{suffix}')
                )
                self.assertEqual((prepared.width, prepared.height), (320, 180))
                self.assertEqual(prepared.display_name, 'holiday')
                with Image.open(BytesIO(prepared.data)) as processed:
                    self.assertEqual(processed.format, 'WEBP')
                    self.assertEqual(processed.size, (320, 180))

    def test_create_stores_one_webp_at_a_uuid_path(self):
        with TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            site = self.make_site()
            image = create_newsletter_image(site, image_upload(name='client-name.png'))

            self.assertTrue(image.stable_path.startswith('newsletter/feature-images/product_site/'))
            self.assertTrue(image.stable_path.endswith('.webp'))
            self.assertEqual(image.file.name, image.stable_path)
            self.assertEqual((image.width, image.height), (1200, 675))
            files = [path for path in Path(media_root).rglob('*') if path.is_file()]
            self.assertEqual(len(files), 1)
            self.assertEqual(files[0].suffix, '.webp')
            self.assertNotIn('client-name', str(files[0]))

    def test_invalid_upload_does_not_create_a_row_or_file(self):
        with TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            site = self.make_site()
            corrupt = SimpleUploadedFile('bad.png', b'not an image', content_type='image/png')

            with self.assertRaises(ValidationError):
                create_newsletter_image(site, corrupt)

            self.assertEqual(NewsletterImage.objects.count(), 0)
            self.assertEqual(list(Path(media_root).rglob('*')), [])

    def test_replace_delete_and_restore_keep_the_stable_path_and_campaign_relationship(self):
        with TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            site = self.make_site()
            campaign = self.make_campaign(site)
            image = create_newsletter_image(site, image_upload(color='red', name='before.png'))
            assign_campaign_feature_image(campaign, image)
            image.refresh_from_db()
            stable_path = image.stable_path
            old_bytes = Path(image.file.path).read_bytes()

            replace_newsletter_image(image, image_upload(color='blue', name='after.png'))
            image.refresh_from_db()
            self.assertEqual(image.stable_path, stable_path)
            self.assertEqual(image.file.name, stable_path)
            self.assertNotEqual(Path(image.file.path).read_bytes(), old_bytes)
            self.assertEqual(image.campaigns.get(), campaign)

            delete_newsletter_image_file(image)
            image.refresh_from_db()
            self.assertEqual(image.stable_path, stable_path)
            self.assertFalse(image.file.name)
            self.assertEqual((image.width, image.height), (0, 0))
            self.assertEqual(image.campaigns.get(), campaign)
            self.assertFalse(Path(media_root, stable_path).exists())

            replace_newsletter_image(image, image_upload(color='green', name='restore.png'))
            image.refresh_from_db()
            self.assertEqual(image.stable_path, stable_path)
            self.assertTrue(Path(media_root, stable_path).exists())
            self.assertEqual(image.campaigns.get(), campaign)

    def test_replace_staging_and_database_failures_restore_the_existing_file(self):
        with TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            site = self.make_site()
            image = create_newsletter_image(site, image_upload(color='red', name='before.png'))
            stable_path = image.stable_path
            old_bytes = Path(image.file.path).read_bytes()

            with patch('apps.newsletter.image_services._stage_bytes', side_effect=OSError('stage failed')):
                with self.assertRaises(OSError):
                    replace_newsletter_image(image, image_upload(color='blue', name='after.png'))
            self.assertEqual(Path(media_root, stable_path).read_bytes(), old_bytes)
            self.assertEqual(list(Path(media_root).rglob('*.tmp')), [])

            with patch.object(NewsletterImage, 'save', side_effect=OSError('database failed')):
                with self.assertRaises(OSError):
                    replace_newsletter_image(image, image_upload(color='green', name='after.png'))
            self.assertEqual(Path(media_root, stable_path).read_bytes(), old_bytes)
            self.assertEqual(list(Path(media_root).rglob('*.tmp')), [])

    def test_campaign_form_rejects_cross_site_change_and_upload_remove_together(self):
        first_site = self.make_site('product_site')
        second_site = self.make_site('primary_site')
        campaign = self.make_campaign(first_site)
        image = create_newsletter_image(first_site, image_upload())
        assign_campaign_feature_image(campaign, image)
        campaign.refresh_from_db()

        form = CampaignAdminForm(
            data={
                'newsletter_site': second_site.pk,
                'subject': campaign.subject,
                'html_content': campaign.html_content,
                'text_content': campaign.text_content,
                'remove_featured_image': 'on',
            },
            files={'featured_image_upload': image_upload(name='replacement.png')},
            instance=campaign,
        )

        self.assertFalse(form.is_valid())
        self.assertIn('newsletter_site', form.errors)
        self.assertIn('featured_image_upload', form.errors)

    def test_campaign_admin_creates_and_removes_an_image_through_the_service(self):
        site = self.make_site()
        admin_user = get_user_model().objects.create_user(username='campaign-image-admin', is_staff=True)
        request = RequestFactory().post('/admin/newsletter/campaign/add/')
        request.user = admin_user
        form = CampaignAdminForm(
            data={
                'newsletter_site': site.pk,
                'subject': 'Campaign with an image',
                'html_content': '<p>Content</p>',
                'text_content': 'Content',
            },
            files={'featured_image_upload': image_upload(name='campaign-upload.png')},
        )
        self.assertTrue(form.is_valid(), form.errors)
        campaign = form.save(commit=False)
        CampaignAdmin(Campaign, admin.site).save_model(request, campaign, form, False)
        campaign.refresh_from_db()

        self.assertIsNotNone(campaign.featured_image_id)
        self.assertTrue(campaign.featured_image.is_available)

        remove_form = CampaignAdminForm(
            data={
                'newsletter_site': site.pk,
                'subject': campaign.subject,
                'html_content': campaign.html_content,
                'text_content': campaign.text_content,
                'remove_featured_image': 'on',
            },
            instance=campaign,
        )
        self.assertTrue(remove_form.is_valid(), remove_form.errors)
        changed_campaign = remove_form.save(commit=False)
        CampaignAdmin(Campaign, admin.site).save_model(request, changed_campaign, remove_form, True)
        campaign.refresh_from_db()
        self.assertIsNone(campaign.featured_image_id)
        self.assertEqual(NewsletterImage.objects.count(), 1)

    def test_campaign_email_uses_current_available_image_and_snapshot_freezes_url(self):
        with TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            site = self.make_site()
            campaign = self.make_campaign(site)
            image = create_newsletter_image(site, image_upload(name='email-image.png'))
            campaign = assign_campaign_feature_image(campaign, image)

            snapshot = build_rendering_snapshot(site, campaign)
            self.assertEqual(snapshot['schema_version'], 2)
            self.assertEqual(snapshot['featured_image_url'], f'http://{site.domain}/media/{image.stable_path}')
            campaign.rendering_snapshot = snapshot
            campaign.save(update_fields=['rendering_snapshot', 'updated_at'])

            rendered = render_campaign_email(campaign)
            image_markup = rendered['html_message'].split('<img src="', 1)[1].split('>', 1)[0]
            self.assertIn(snapshot['featured_image_url'], image_markup)
            self.assertIn('max-width:800px', rendered['html_message'])
            self.assertIn('height:auto', rendered['html_message'])
            self.assertNotIn('height=', image_markup)
            self.assertNotIn(image.stable_path, rendered['message'])

            delete_newsletter_image_file(image)
            campaign.refresh_from_db()
            live_rendered = render_campaign_email(campaign)
            self.assertIn(f'src="{snapshot["featured_image_url"]}"', live_rendered['html_message'])

            campaign.rendering_snapshot = {}
            campaign.save(update_fields=['rendering_snapshot', 'updated_at'])
            self.assertNotIn('<img ', render_campaign_email(campaign)['html_message'])

    def test_campaign_preview_uses_current_featured_image_after_snapshot_exists(self):
        with TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            site = self.make_site()
            campaign = self.make_campaign(site)
            campaign.rendering_snapshot = build_rendering_snapshot(site, campaign)
            campaign.save(update_fields=['rendering_snapshot', 'updated_at'])

            image = create_newsletter_image(site, image_upload(name='preview-image.png'))
            campaign = assign_campaign_feature_image(campaign, image)

            preview = render_campaign_email(campaign, preview=True)

            self.assertIn(f'src="http://{site.domain}/media/{image.stable_path}"', preview['html_message'])

            local_preview = render_campaign_email(
                campaign,
                preview=True,
                preview_media_origin='http://dev-admin.localhost:8000',
            )
            self.assertIn(
                f'src="http://dev-admin.localhost:8000/media/{image.stable_path}"',
                local_preview['html_message'],
            )


class NewsletterImageAdminTests(NewsletterImageServiceTests):
    def make_user(self, username='image-admin', *codenames):
        user = get_user_model().objects.create_user(username=username, password='password', is_staff=True)
        user.is_verified = lambda: True
        permissions = Permission.objects.filter(content_type__app_label='newsletter', codename__in=codenames)
        user.user_permissions.add(*permissions)
        return user

    def add_message_storage(self, request):
        request.session = {}
        request._messages = FallbackStorage(request)

    def test_images_admin_is_campaign_permission_scoped_and_has_no_add_or_actions(self):
        with TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            site = self.make_site()
            campaign = self.make_campaign(site)
            image = create_newsletter_image(site, image_upload())
            assign_campaign_feature_image(campaign, image)
            image_admin = NewsletterImageAdmin(NewsletterImage, admin.site)
            request = RequestFactory().get('/admin/newsletter/newsletterimage/')
            request.user = self.make_user('image-list', 'view_campaign')

            queryset = image_admin.get_queryset(request)

            self.assertEqual(queryset.get().pk, image.pk)
            self.assertFalse(image_admin.has_add_permission(request))
            self.assertEqual(image_admin.get_actions(request), {})
            self.assertTrue(image_admin.has_view_permission(request, image))
            self.assertFalse(image_admin.has_change_permission(request, image))

    def test_management_and_replace_get_are_private_review_pages_and_do_not_write(self):
        with TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            site = self.make_site()
            campaign = self.make_campaign(site)
            image = create_newsletter_image(site, image_upload())
            assign_campaign_feature_image(campaign, image)
            image_admin = NewsletterImageAdmin(NewsletterImage, admin.site)
            user = self.make_user('image-change', 'view_campaign', 'change_campaign')

            detail_request = RequestFactory().get('/admin/newsletter/newsletterimage/1/change/')
            detail_request.user = user
            detail_response = image_admin.change_view(detail_request, image.pk)

            self.assertEqual(detail_response.status_code, 200)
            self.assertEqual(detail_response['X-Robots-Tag'], 'noindex, nofollow, noarchive')
            self.assertEqual(detail_response.content.decode().count('<h1'), 1)
            self.assertContains(detail_response, campaign.subject)
            self.assertContains(detail_response, 'Replace image')

            before = Path(image.file.path).read_bytes()
            replace_request = RequestFactory().get('/admin/newsletter/newsletterimage/1/replace/')
            replace_request.user = user
            replace_response = image_admin.replace(replace_request, image.pk)

            self.assertEqual(replace_response.status_code, 200)
            self.assertContains(replace_response, 'Review the campaigns below before replacing this image.')
            self.assertEqual(Path(image.file.path).read_bytes(), before)

            delete_request = RequestFactory().get('/admin/newsletter/newsletterimage/1/delete-file/')
            delete_request.user = user
            delete_response = image_admin.delete_file(delete_request, image.pk)

            self.assertContains(
                delete_response,
                'class="button newsletter-image-admin__button--danger"',
            )

    def test_campaign_image_action_failure_redirects_to_retry(self):
        site = self.make_site()
        campaign = self.make_campaign(site)
        campaign_admin = CampaignAdmin(Campaign, admin.site)
        request = RequestFactory().post(
            f'/admin/newsletter/campaign/{campaign.pk}/change/',
            {'remove_featured_image': 'on'},
        )
        request.user = self.make_user('campaign-image-retry', 'change_campaign')
        self.add_message_storage(request)

        with patch.object(
            admin.ModelAdmin,
            'changeform_view',
            side_effect=NewsletterImageStorageError('storage unavailable'),
        ):
            response = campaign_admin.changeform_view(request, str(campaign.pk))

        self.assertEqual(
            response.url,
            reverse('admin:newsletter_campaign_change', args=(campaign.pk,)),
        )
        self.assertIn('try again', ' '.join(str(message) for message in get_messages(request)))

    def test_image_admin_checks_committed_replace_and_delete_state(self):
        with TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            site = self.make_site()
            campaign = self.make_campaign(site)
            image = create_newsletter_image(site, image_upload())
            assign_campaign_feature_image(campaign, image)
            image_admin = NewsletterImageAdmin(NewsletterImage, admin.site)
            user = self.make_user('image-state-check', 'view_campaign', 'change_campaign')

            delete_request = RequestFactory().post(
                f'/admin/newsletter/newsletterimage/{image.pk}/delete-file/',
                {'confirm': 'True'},
            )
            delete_request.user = user
            with patch('apps.newsletter.admin.delete_newsletter_image_file', return_value=image):
                delete_response = image_admin.delete_file(delete_request, image.pk)
            self.assertContains(delete_response, 'The image deletion could not be confirmed.')

            Path(image.file.path).unlink()
            replace_request = RequestFactory().post(
                f'/admin/newsletter/newsletterimage/{image.pk}/replace/',
                {'upload': image_upload(name='replacement.png')},
            )
            replace_request.user = user
            with patch('apps.newsletter.admin.replace_newsletter_image', return_value=image):
                replace_response = image_admin.replace(replace_request, image.pk)
            self.assertContains(replace_response, 'The image change could not be confirmed.')

    def test_campaign_image_action_checks_committed_file_state(self):
        with TemporaryDirectory() as media_root, override_settings(MEDIA_ROOT=media_root):
            site = self.make_site()
            campaign = self.make_campaign(site)
            image = create_newsletter_image(site, image_upload())
            campaign = assign_campaign_feature_image(campaign, image)
            campaign_admin = CampaignAdmin(Campaign, admin.site)

            successful_request = RequestFactory().post(
                f'/admin/newsletter/campaign/{campaign.pk}/change/',
                {'featured_image_upload': image_upload(name='replacement.png')},
            )
            successful_request.user = self.make_user('campaign-image-check', 'change_campaign')
            self.add_message_storage(successful_request)
            successful_request._newsletter_campaign_image_action_state = {
                'campaign_id': campaign.pk,
                'image_id': image.pk,
            }
            expected_response = HttpResponseRedirect('/saved/')
            with patch.object(admin.ModelAdmin, 'changeform_view', return_value=expected_response):
                response = campaign_admin.changeform_view(successful_request, str(campaign.pk))
            self.assertIs(response, expected_response)

            Path(image.file.path).unlink()
            failed_request = RequestFactory().post(
                f'/admin/newsletter/campaign/{campaign.pk}/change/',
                {'featured_image_upload': image_upload(name='replacement.png')},
            )
            failed_request.user = successful_request.user
            self.add_message_storage(failed_request)
            failed_request._newsletter_campaign_image_action_state = {
                'campaign_id': campaign.pk,
                'image_id': image.pk,
            }
            with patch.object(admin.ModelAdmin, 'changeform_view', return_value=expected_response):
                response = campaign_admin.changeform_view(failed_request, str(campaign.pk))

            self.assertEqual(
                response.url,
                reverse('admin:newsletter_campaign_change', args=(campaign.pk,)),
            )
            self.assertIn('try again', ' '.join(str(message) for message in get_messages(failed_request)))
