from django import forms
from django.conf import settings
from django.contrib.admin.widgets import AdminSplitDateTime
from django.db.models import Q
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from apps.core.sites import get_site_slug_choices
from apps.core.image_processing import validate_image_bytes

from .email_rendering import sanitize_campaign_html
from .models import Campaign, NewsletterSite, Subscription, normalize_email_address


class SubscriptionForm(forms.Form):
    email = forms.EmailField(
        label='Email address',
        max_length=254,
        widget=forms.EmailInput(attrs={'autocomplete': 'email'}),
    )
    company = forms.CharField(required=False, widget=forms.HiddenInput)
    form_token = forms.CharField(required=False, widget=forms.HiddenInput)
    verification_token = forms.CharField(required=False, widget=forms.HiddenInput)
    verification_answer = forms.CharField(
        required=False,
        max_length=10,
        widget=forms.TextInput(attrs={'autocomplete': 'off', 'inputmode': 'numeric'}),
    )

    def clean_email(self):
        return normalize_email_address(self.cleaned_data['email'])

    def clean(self):
        cleaned_data = super().clean()
        if self.has_error('email'):
            self.fields['email'].widget.attrs.update({
                'aria-describedby': 'email-error',
                'aria-invalid': 'true',
            })
        return cleaned_data


class NewsletterSiteAdminForm(forms.ModelForm):
    site_slug = forms.ChoiceField(label=_('Website'))

    class Meta:
        model = NewsletterSite
        fields = '__all__'
        help_texts = {
            'email_header_text': 'Plain text identity shown in every campaign email.',
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if 'site_slug' in self.fields:
            self.fields['site_slug'].choices = get_site_slug_choices()
            self.fields['site_slug'].help_text = 'Must match one of the configured public sites.'
        if 'is_active' in self.fields:
            self.fields['is_active'].help_text = _(
                'Activation requires a valid same-site sender, links, and email template.'
            )


class NewsletterDashboardFilterForm(forms.Form):
    site = forms.TypedChoiceField(
        label=_('Website'),
        required=False,
        coerce=int,
        empty_value=None,
    )

    def __init__(self, *args, visible_sites=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['site'].choices = [
            ('', _('All websites')),
            *((site.pk, site.name) for site in visible_sites),
        ]


class CampaignAdminForm(forms.ModelForm):
    featured_image_upload = forms.ImageField(
        label=_('Featured image'),
        required=False,
        help_text=_(
            'Optional. Stored at no more than 1200px wide and displayed at no more than 800px in email.'
        ),
    )
    remove_featured_image = forms.BooleanField(
        label=_('Remove image'),
        required=False,
    )

    class Meta:
        model = Campaign
        fields = ['newsletter_site', 'subject', 'html_content', 'text_content']
        widgets = {
            'html_content': forms.Textarea(attrs={'rows': 16}),
            'text_content': forms.Textarea(attrs={'rows': 12}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        site_query = Q(is_active=True)
        if self.instance and self.instance.newsletter_site_id:
            site_query |= Q(pk=self.instance.newsletter_site_id)
        if 'newsletter_site' in self.fields:
            self.fields['newsletter_site'].queryset = NewsletterSite.objects.filter(site_query).order_by('name', 'pk')
        if 'html_content' in self.fields:
            self.fields['html_content'].help_text = _(
                'Content-box HTML only. The website email template supplies the surrounding presentation.'
            )
        if 'text_content' in self.fields:
            self.fields['text_content'].help_text = 'Required plain-text alternative for accessible and fallback delivery.'
        editable = not self.instance.pk or self.instance.status in {Campaign.Status.DRAFT, Campaign.Status.SCHEDULED}
        if not editable:
            self.fields['featured_image_upload'].disabled = True
            self.fields['remove_featured_image'].widget = forms.HiddenInput()
            self.fields['remove_featured_image'].disabled = True
        elif not self.instance.featured_image_id:
            self.fields['remove_featured_image'].widget = forms.HiddenInput()
            self.fields['remove_featured_image'].disabled = True

    def clean_subject(self):
        subject = self.cleaned_data['subject'].strip()
        if '\r' in subject or '\n' in subject:
            raise forms.ValidationError('Subject lines cannot contain line breaks.')
        return subject

    def clean_html_content(self):
        content = self.cleaned_data['html_content'].replace('\r\n', '\n').replace('\r', '\n')
        sanitized = sanitize_campaign_html(content)
        if sanitized != content:
            raise forms.ValidationError('Remove unsupported HTML, scripts, styles, classes, or unsafe links.')
        return sanitized

    def clean_text_content(self):
        content = self.cleaned_data['text_content'].strip()
        if not content:
            raise forms.ValidationError('Enter a plain-text alternative.')
        return content

    def clean_featured_image_upload(self):
        upload = self.cleaned_data.get('featured_image_upload')
        if upload:
            validate_image_bytes(
                upload,
                max_bytes=getattr(settings, 'BLOG_IMAGE_MAX_BYTES', 15 * 1024 * 1024),
                max_pixels=getattr(settings, 'BLOG_IMAGE_MAX_PIXELS', 40_000_000),
            )
        return upload

    def clean(self):
        cleaned_data = super().clean()
        upload = cleaned_data.get('featured_image_upload')
        remove = cleaned_data.get('remove_featured_image')
        if upload and remove:
            self.add_error('featured_image_upload', _('Choose a replacement or remove the image, not both.'))
        current_image = getattr(self.instance, 'featured_image', None)
        selected_site = cleaned_data.get('newsletter_site')
        if current_image and selected_site and current_image.newsletter_site_id != selected_site.pk:
            self.add_error(
                'newsletter_site',
                _('Remove the current featured image before changing the campaign website.'),
            )
        if upload and current_image and current_image.is_available:
            self.add_error(
                'featured_image_upload',
                _('Manage the current image to review its campaign usage before replacing it.'),
            )
        return cleaned_data


class SubscriptionAdminForm(forms.ModelForm):
    class Meta:
        model = Subscription
        fields = ['newsletter_site', 'email']

    def clean_email(self):
        return normalize_email_address(self.cleaned_data['email'])


class TestEmailForm(forms.Form):
    recipient = forms.EmailField(
        label='Test recipient',
        max_length=254,
        initial='admin@example.com',
    )


class ScheduleCampaignForm(forms.Form):
    scheduled_for = forms.SplitDateTimeField(
        label='Scheduled time',
        widget=AdminSplitDateTime,
    )

    def clean_scheduled_for(self):
        scheduled_for = self.cleaned_data['scheduled_for']
        if timezone.is_naive(scheduled_for):
            scheduled_for = timezone.make_aware(scheduled_for, timezone.get_current_timezone())
        if scheduled_for <= timezone.now():
            raise forms.ValidationError('Choose a future UTC date and time.')
        return scheduled_for


class ConfirmActionForm(forms.Form):
    confirm = forms.BooleanField(widget=forms.HiddenInput, initial=True, required=True)


class NewsletterImageReplacementForm(forms.Form):
    upload = forms.ImageField(label=_('Replacement image'), required=True)

    def clean_upload(self):
        upload = self.cleaned_data['upload']
        validate_image_bytes(
            upload,
            max_bytes=getattr(settings, 'BLOG_IMAGE_MAX_BYTES', 15 * 1024 * 1024),
            max_pixels=getattr(settings, 'BLOG_IMAGE_MAX_PIXELS', 40_000_000),
        )
        return upload


class NewsletterImageDeleteForm(forms.Form):
    confirm = forms.BooleanField(widget=forms.HiddenInput, initial=True, required=True)
