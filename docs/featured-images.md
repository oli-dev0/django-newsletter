# Newsletter Featured Images

Campaigns can include one optional Newsletter-owned featured image. The feature
uses stable public media URLs so replacement or restoration can preserve links
already captured in campaign snapshots and delivered messages.

## Admin behavior

Campaign editors can upload, assign, replace, or remove a featured image while
the campaign remains editable. Images are owned by one `NewsletterSite`, and a
campaign can select only an image from the same site.

The read-only Images section lists existing records and permission-scoped
campaign usage. Images enter the library through campaign editing; there is no
independent Add image action. Authorized staff can replace a file, soft-delete
it, or restore a deleted file from the image management page.

Mutation requires campaign change permission, visibility of the image, and
visibility of all campaign usage. Hidden usage blocks replacement and deletion
rather than allowing a partial-scope change.

## Processing and storage

`NewsletterImage` stores one generated `stable_path`, processed file,
dimensions, availability state, and site owner. Uploads accept the supported
raster formats, validate decoded size/content, discard the original, and write
one non-upscaled WebP at a maximum width of 1200px. Email presentation caps the
display at 800px; that is not the storage processing limit.

Replacement writes to the exact stable path. Soft deletion removes the
physical file while retaining the row, stable path, and protected campaign
relationships. Restoration writes a new valid file to that same path.

The feature requires storage with a safe local filesystem path because staged
replacement, exact-path writes, rollback compensation, and committed-state
checks use filesystem operations.

## Transaction boundary

Database transactions do not roll back file writes. `image_services.py` stages
and restores file/database state explicitly. After successful Admin operations,
the committed-state checks verify that available images have the stable name,
valid dimensions, and an existing file, while deleted tombstones have no file
and zero dimensions. Inconsistent operations return retry guidance instead of
claiming success.

`Campaign.featured_image` uses `PROTECT`. Starting a send snapshots the absolute
image URL. Later replacement keeps that URL stable; deletion hides the image
from new previews but does not rewrite an existing snapshot.

## Rendering

The shared featured-image email partial is decorative (`alt=""`), responsive,
and omitted completely when no usable absolute URL exists. Site-specific
campaign shells place that partial within their own presentation.

## Implementation map

- Models and migration: `NewsletterImage`, `Campaign.featured_image`, migration
  `0007_newsletterimage_campaign_featured_image`
- Processing and rollback: `apps/newsletter/image_services.py`
- Permission-scoped selectors: `apps/newsletter/selectors.py`
- Admin actions and forms: `apps/newsletter/admin.py`, `forms.py`
- Email fragment: `templates/newsletter/email/_featured_image.html`

## Tests

`tests/newsletter/test_images.py` covers validation, WebP conversion, the 1200px
cap, stable paths, replacement, soft deletion, restoration, same-site forms,
Admin actions, snapshots, permission scoping, and database/filesystem recovery.

Real-browser campaign controls and rendering across email clients remain manual
verification boundaries.
