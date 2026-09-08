# Newsletter database

## Models

### `NewsletterSite`

One newsletter identity per core site slug. It stores sender/reply-to details,
active and double-opt-in flags, same-site public URLs, editable public copy,
and email header/logo identity. It does not store an email template choice,
footer text, or footer links. The slug is unique. Site URLs/domain are checked
against the settings-owned core site registry. Subscriptions and campaigns use
`PROTECT`, so history is deactivated rather than cascaded away.

### `Subscription`

One normalized email per site, enforced by
`newsletter_site_email_unique`. Status is `pending`, `active`, or
`unsubscribed`; lifecycle timestamps are model-validated. A unique UUID
`public_id` is used in signed links. Retained confirmation emails are linked
through a private many-to-many relation.

Common site/status/creation reads use `newsletter_sub_status_created`.

### `SubscriptionAttempt`

Short-lived site-scoped HMAC digests for normalized email and trusted client
IP. Separate composite indexes support both throttle windows. There is no raw
IP column.

### `NewsletterImage`

One processed campaign image owned by a `NewsletterSite`. `stable_path` is a
unique UUID-based WebP path; `file`, `width`, and `height` describe the current
available file. `created_by` is nullable and uses `SET_NULL`.

Removing a file retains the row, stable path, website ownership, and campaign
relationships while clearing `file` and setting both dimensions to zero. This
tombstone can be restored at the same path, preserving its URL and protected
campaign references.

### `Campaign`

Stores site, subject, sanitized HTML source, required plain text, lifecycle
state, schedule/request/completion timestamps, target count, immutable
rendering snapshot, and a bounded operator-safe error. Its optional
`featured_image` relation uses `PROTECT`; model validation requires the image
and campaign to belong to the same newsletter site.

Due work is indexed by status/schedule; site Admin reads are indexed by
site/status/creation.

### `CampaignDelivery`

One durable outcome per campaign/subscription. Status is `pending`, `queued`,
`sent`, `failed`, or `skipped_unsubscribed`.

`subscription` and `post_office_email` are nullable `SET_NULL` relations.
This permits privacy deletion and raw queue retention cleanup while keeping
anonymized delivery history. The campaign relation is `CASCADE`.

The campaign/subscription unique constraint prevents duplicate recipient rows.
The nullable subscription means PostgreSQL permits multiple anonymized rows
for one campaign after deletion; service locks and state transitions prevent
new duplicate live deliveries.

### `CampaignDeliveryAttempt`

Records each campaign-linked Post Office log once by unique log ID. Attempt
timestamps are the durable source for daily/monthly quota accounting, even
after subscriber privacy deletion.

### `NewsletterDispatchLease`

One named renewable lease prevents overlapping processor work. Expiry permits
recovery after a crashed task.

### `MailtrapWebhookEvent`

Stores accepted Mailtrap webhook events until the newsletter processor handles
them. `event_id` is unique for provider-delivery idempotency; the event type,
Bulk/Transactional stream, normalized recipient email, sending domain, and
received/processed timestamps support safe synchronization and retention.
Only Bulk `unsubscribe` events change subscription state. Unknown or unrelated
events are accepted and marked processed without changing consent.

## Migrations

- `0001_initial`: newsletter schema, Post Office dependency, indexes, and
  uniqueness constraints.
- `0002_campaigndeliveryattempt`: durable attempt accounting.
- `0003_alter_campaigndelivery_options`: requested singular Admin label and
  deterministic ordering.
- `0004_mailtrapwebhookevent`: durable Mailtrap webhook event storage and
  provider-event index.
- `0005_remove_newsletter_footer_configuration`: removes the unused footer text
  column and structured footer-link table.
- `0006_remove_newsletter_email_accent_color`: removes the superseded editable
  email accent color.
- `0007_newsletterimage_campaign_featured_image`: adds `NewsletterImage` and
  the optional protected campaign featured-image relation.

Migration `0005` intentionally discards existing footer configuration. A
schema reversal cannot restore that content, and an older application revision
that still selects those fields is not compatible with the migrated schema.
Create a usable database backup before applying this migration.

## Transactions and query patterns

- Subscription transitions lock the site/email row and use the database
  uniqueness constraint as the final concurrency guard.
- Campaign start locks the campaign, snapshots content, and bulk-creates one
  delivery per active site subscription.
- Queueing locks subscriptions before deliveries to match privacy deletion's
  lock order and avoid deadlocks.
- Mailtrap event processing locks each unprocessed provider event and the
  matching site subscription, making webhook retries and duplicate deliveries
  idempotent.
- Admin campaign summaries use conditional `Count` annotations and
  `select_related`; recipient detail uses filtered, deterministic querysets.
- Featured-image replacement and deletion lock the image row. The stable file
  path and previous bytes are retained so a processing or database failure can
  restore the prior state; Admin performs a separate committed-state check
  because database rollback cannot undo filesystem mutations.

## Retention and deletion

- Subscription attempts older than 48 hours are removed by default.
- Raw Post Office email/log content is cleaned after 90 days by default.
- Processed Mailtrap webhook events are cleaned after 90 days by default.
- Campaign, delivery, and attempt history remains.
- Privacy deletion removes one site's consent row and linked raw queue data,
  nulls delivery ownership, and does not touch the same email on another site.
