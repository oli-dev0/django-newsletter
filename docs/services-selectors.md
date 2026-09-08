# Newsletter services and selectors

## Service ownership

Views and Admin orchestrate; `services.py` owns state changes.

| Service | Responsibility |
| --- | --- |
| `subscribe` | Idempotent new, pending, active, and resubscribe transitions |
| `resend_subscription_confirmation` | Explicit Admin resend and old-token invalidation |
| `confirm_subscription` | 24-hour, versioned, site-scoped activation |
| `unsubscribe` | Immediate site-scoped withdrawal |
| `delete_subscription_data` | Site-scoped privacy deletion and raw queue cleanup |
| `preview_campaign` | Shared renderer preview |
| `queue_test_campaign` | Marked Bulk test without delivery/campaign mutation |
| `schedule_campaign` / `cancel_scheduled_campaign` | Draft scheduling lifecycle |
| `request_campaign_send` / `start_campaign` | Double-send guard, recipient lock, snapshot |
| `queue_pending_campaign_deliveries` | Bounded eligibility recheck and queue creation |
| `skip_queued_unsubscribed_deliveries` | Removes queued mail after consent withdrawal |
| `reconcile_delivery_statuses` | Maps Post Office state into durable delivery state |
| `retry_failed_deliveries` | Rechecks consent and requeues eligible failures |
| `complete_finished_campaigns` | Sets terminal campaign result |
| lease helpers | Acquire, renew, and release the singleton processor lease |
| quota helpers | Count durable attempts and admit/defer campaign work |
| `cleanup_newsletter_data` | Throttle and Post Office retention cleanup |
| `process_mailtrap_unsubscribe_events` | Idempotent Bulk unsubscribe webhook synchronization |
| `cleanup_mailtrap_webhook_events` | Retention cleanup for processed provider events |

Detailed feature ownership is documented in
[campaign-delivery.md](./campaign-delivery.md),
[email-templates.md](./email-templates.md), and
[featured-images.md](./featured-images.md).

## Selector ownership

| Selector | Consumer |
| --- | --- |
| `get_newsletter_site_for_request` | Public host/site validation |
| `get_active_newsletter_site_for_home` | Optional site-owned homepage integration |
| `get_subscription_for_token` | Site-scoped token lookup helper |
| `get_active_subscriber_count` | Admin send scope |
| `get_campaigns_with_delivery_counts` | Campaign and delivery summary Admin |
| `get_campaign_with_delivery_counts` | Campaign object actions |
| `get_campaign_deliveries` | Recipient delivery detail |
| `get_due_campaigns` | Scheduled processor |
| `get_retryable_failed_deliveries` | Admin retry scope |
| `get_dashboard_readiness_summary` | Site-scoped branding, delivery, and template availability warnings |
| `get_permission_scoped_newsletter_images` | Images visible through permitted sites or campaigns |
| `get_newsletter_image_changelist_queryset` | Images Admin rows and visible campaign-usage counts |
| `get_newsletter_image_campaign_usage` | Permission-scoped campaign references for an image |
| `can_mutate_newsletter_image` | Replacement/deletion guard, including hidden campaign usage |

The full dashboard permission, query, and failure contract is documented in
[dashboard.md](./dashboard.md).

Template-related reads are documented in
[email-templates.md](./email-templates.md); they are intentionally small
functions rather than database selectors.

## Visibility and permission rules

- Public reads require matching core site ownership.
- Home forms use active site records; delivery must also be enabled before a
  POST is accepted.
- Campaign recipients are always restricted to active subscriptions for the
  campaign's site.
- Admin querysets use normal Django model permissions; delivery history is
  read-only.
- Service functions revalidate state and configuration instead of trusting
  form fields, URL values, or displayed counts.
- Image mutation requires campaign change permission, visibility of the image,
  and no campaign usage hidden from the operator. Campaign assignment also
  revalidates editability and same-site ownership under database locks.
