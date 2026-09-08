import logging
import os
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path, PurePosixPath
from uuid import uuid4

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from django.utils.text import get_valid_filename
from django.utils.translation import gettext as _
from PIL import Image, UnidentifiedImageError

from apps.core.image_processing import (
    encode_image_bytes,
    normalize_image,
    resize_to_max_width,
    validate_image_bytes,
)

from .models import Campaign, NewsletterImage


logger = logging.getLogger(__name__)

NEWSLETTER_IMAGE_MAX_WIDTH = 1200
IMAGE_MAX_BYTES = 15 * 1024 * 1024
IMAGE_MAX_PIXELS = 40_000_000


class NewsletterImageStorageError(Exception):
    """Raised when the configured storage cannot safely publish a stable file."""


@dataclass(frozen=True)
class PreparedNewsletterImage:
    data: bytes
    width: int
    height: int
    display_name: str


def _display_name(filename):
    filename = str(filename or '').replace('\\', '/')
    base_name = PurePosixPath(filename).name
    stem = Path(base_name).stem
    return (get_valid_filename(stem).strip() or _('Featured image'))[:120]


def prepare_newsletter_image(uploaded_file):
    """Validate and prepare one upload without writing it to media storage."""
    validate_image_bytes(
        uploaded_file,
        max_bytes=getattr(settings, 'BLOG_IMAGE_MAX_BYTES', IMAGE_MAX_BYTES),
        max_pixels=getattr(settings, 'BLOG_IMAGE_MAX_PIXELS', IMAGE_MAX_PIXELS),
        size_message=_('Images must be 15 MB or smaller.'),
        format_message=_('Use a JPEG, PNG, or WebP image.'),
        animation_message=_('Animated images are not supported.'),
        pixel_message=_('Images must contain 40 megapixels or fewer.'),
        invalid_message=_('The uploaded file is not a valid image.'),
    )
    try:
        uploaded_file.seek(0)
        source_bytes = uploaded_file.read()
        with Image.open(BytesIO(source_bytes)) as source:
            source_format = source.format
            normalized = normalize_image(
                source,
                source_format=source_format,
                normalize_mode=True,
            )
            try:
                processed = resize_to_max_width(normalized, NEWSLETTER_IMAGE_MAX_WIDTH)
                try:
                    data = encode_image_bytes(processed, image_format='WEBP')
                    width, height = processed.size
                finally:
                    processed.close()
            finally:
                if normalized is not source:
                    normalized.close()
    except (Image.DecompressionBombError, UnidentifiedImageError, OSError, ValueError) as error:
        raise ValidationError(_('The image could not be processed.')) from error
    finally:
        uploaded_file.seek(0)

    return PreparedNewsletterImage(
        data=data,
        width=width,
        height=height,
        display_name=_display_name(getattr(uploaded_file, 'name', '')),
    )


def stable_newsletter_image_path(site):
    now = timezone.now()
    return f'newsletter/feature-images/{site.site_slug}/{now:%Y/%m}/{uuid4()}.webp'


def _storage_path(storage, name):
    if not name:
        raise NewsletterImageStorageError('A stable image path is required.')
    relative = PurePosixPath(str(name))
    if relative.is_absolute() or '..' in relative.parts:
        raise NewsletterImageStorageError('The stable image path is unsafe.')
    try:
        path = Path(storage.path(str(name)))
        root = Path(storage.location).resolve()
    except (AttributeError, NotImplementedError, TypeError) as error:
        raise NewsletterImageStorageError('Newsletter images require local filesystem storage.') from error
    resolved = path.resolve()
    if resolved != root and root not in resolved.parents:
        raise NewsletterImageStorageError('The stable image path is outside media storage.')
    return path


def _image_storage():
    return NewsletterImage._meta.get_field('file').storage


def _path_exists(path):
    return path.exists() or path.is_symlink()


def _delete_path(path):
    if _path_exists(path):
        path.unlink()


def _force_delete_path(path):
    if _path_exists(path):
        os.unlink(path)


def _stage_bytes(target, data):
    target.parent.mkdir(parents=True, exist_ok=True)
    candidate = target.with_name(f'{target.name}.candidate-{uuid4().hex}.tmp')
    with candidate.open('xb') as staged:
        staged.write(data)
        staged.flush()
        os.fsync(staged.fileno())
    return candidate


def _backup_path(target):
    return target.with_name(f'{target.name}.backup-{uuid4().hex}.tmp')


def _restore_target(target, backup):
    if _path_exists(target):
        _force_delete_path(target)
    if backup is not None and _path_exists(backup):
        os.replace(backup, target)


def _save_available_state(image, prepared):
    image.name = prepared.display_name
    image.file = image.stable_path
    image.width = prepared.width
    image.height = prepared.height
    image.save(update_fields=['name', 'file', 'width', 'height', 'updated_at'])


def create_newsletter_image(site, upload, actor=None):
    prepared = prepare_newsletter_image(upload)
    stable_path = stable_newsletter_image_path(site)
    storage = _image_storage()
    target = _storage_path(storage, stable_path)
    candidate = None
    published = False
    try:
        candidate = _stage_bytes(target, prepared.data)
        os.replace(candidate, target)
        candidate = None
        published = True
        image = NewsletterImage.objects.create(
            newsletter_site=site,
            name=prepared.display_name,
            stable_path=stable_path,
            file=stable_path,
            width=prepared.width,
            height=prepared.height,
            created_by=actor if getattr(actor, 'is_authenticated', False) else None,
        )
        return image
    except Exception:
        if candidate is not None:
            try:
                _delete_path(candidate)
            except OSError:
                logger.warning('Newsletter image candidate cleanup failed for new image')
        if published:
            try:
                _delete_path(target)
            except OSError:
                logger.warning('Newsletter image cleanup failed after new image failure')
        logger.exception('Newsletter image creation failed for site %s', site.pk)
        raise


def replace_newsletter_image(image, upload):
    prepared = prepare_newsletter_image(upload)
    candidate = None
    backup = None
    target = None
    file_touched = False
    try:
        with transaction.atomic():
            locked = NewsletterImage.objects.select_for_update().get(pk=image.pk)
            storage = locked.file.storage
            target = _storage_path(storage, locked.stable_path)
            candidate = _stage_bytes(target, prepared.data)
            if _path_exists(target):
                backup_path = _backup_path(target)
                os.replace(target, backup_path)
                backup = backup_path
                file_touched = True
            # Replacement deliberately targets the existing stable path so generated email URLs never change.
            os.replace(candidate, target)
            candidate = None
            file_touched = True
            _save_available_state(locked, prepared)
            if backup is not None:
                _delete_path(backup)
                backup = None
        return locked
    except Exception:
        if target is not None and file_touched:
            try:
                _restore_target(target, backup)
                backup = None
            except OSError:
                logger.exception('Newsletter image file rollback failed for image %s', image.pk)
        if candidate is not None:
            try:
                _delete_path(candidate)
            except OSError:
                logger.warning('Newsletter image candidate cleanup failed for image %s', image.pk)
        logger.exception('Newsletter image replacement failed for image %s', image.pk)
        raise


def delete_newsletter_image_file(image):
    backup = None
    target = None
    file_touched = False
    try:
        with transaction.atomic():
            locked = NewsletterImage.objects.select_for_update().get(pk=image.pk)
            storage = locked.file.storage
            target = _storage_path(storage, locked.stable_path)
            if not _path_exists(target) and not locked.file:
                return locked
            if _path_exists(target):
                backup_path = _backup_path(target)
                os.replace(target, backup_path)
                backup = backup_path
                file_touched = True
            locked.file = ''
            locked.width = 0
            locked.height = 0
            locked.save(update_fields=['file', 'width', 'height', 'updated_at'])
            if backup is not None:
                _delete_path(backup)
                backup = None
        return locked
    except Exception:
        if target is not None and backup is not None and file_touched:
            try:
                _restore_target(target, backup)
                backup = None
            except OSError:
                logger.exception('Newsletter image file rollback failed for image %s', image.pk)
        logger.exception('Newsletter image deletion failed for image %s', image.pk)
        raise


def assign_campaign_feature_image(campaign, image):
    with transaction.atomic():
        locked_campaign = Campaign.objects.select_for_update().select_related('newsletter_site').get(pk=campaign.pk)
        locked_image = NewsletterImage.objects.select_for_update().get(pk=image.pk)
        if locked_campaign.status not in {Campaign.Status.DRAFT, Campaign.Status.SCHEDULED}:
            raise ValidationError({'featured_image': _('This campaign cannot change its featured image.')})
        if locked_campaign.newsletter_site_id != locked_image.newsletter_site_id:
            raise ValidationError({'featured_image': _('Choose an image owned by the campaign website.')})
        if not locked_image.is_available:
            raise ValidationError({'featured_image': _('Restore the image before assigning it to a campaign.')})
        locked_campaign.featured_image = locked_image
        locked_campaign.save(update_fields=['featured_image', 'updated_at'])
    return locked_campaign


def remove_campaign_feature_image(campaign):
    with transaction.atomic():
        locked_campaign = Campaign.objects.select_for_update().get(pk=campaign.pk)
        if locked_campaign.status not in {Campaign.Status.DRAFT, Campaign.Status.SCHEDULED}:
            raise ValidationError({'featured_image': _('This campaign cannot change its featured image.')})
        locked_campaign.featured_image = None
        locked_campaign.save(update_fields=['featured_image', 'updated_at'])
    return locked_campaign


def discard_unassigned_newsletter_image(image):
    """Compensate a just-created asset when campaign assignment cannot finish."""
    with transaction.atomic():
        locked = NewsletterImage.objects.select_for_update().get(pk=image.pk)
        if locked.campaigns.exists():
            raise ValidationError(_('The newsletter image is already in use.'))
        target = _storage_path(locked.file.storage, locked.stable_path)
        _delete_path(target)
        locked.delete()
