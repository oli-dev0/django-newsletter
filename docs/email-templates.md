# Newsletter Email Templates

Newsletter email presentation is selected automatically from code by website.
Administrators can inspect the resolved family and preview it, but cannot store,
edit, or choose template markup in the database.

## Template families

`apps/newsletter/email_templates.py` resolves one family from the Newsletter
site slug. Product Site, the primary site, and Secondary Site have explicit
families. An identified shared family is the deliberate fallback for an
otherwise unregistered slug.

Each family owns confirmation, campaign, and representative preview HTML.
Shared Newsletter code owns sanitized message content and plain-text output.
Footer presentation is template-owned; `NewsletterSite` stores sender and
header/logo identity but not editable footer text or footer-link rows.

The same family is resolved whenever a message renders. A campaign snapshot
freezes campaign/site presentation data, but it does not copy template code.
Deploying a template change therefore affects messages rendered after that
deployment, including pending work from an already scheduled campaign.

## Admin preview

The Newsletter Site change page shows the current template name and availability
as read-only state. Authorized staff can open a private preview containing
synthetic, non-personal content. HTML renders in a sandboxed iframe and the
plain-text alternative is shown alongside it.

Preview does not use a real subscriber address, token, consent state, or
campaign recipient. Normal model view permission is required.

## Fail-closed behavior

The complete resolved family must load and render safely. A configured family
that is missing, syntactically invalid, or unrenderable blocks confirmation,
campaign preview, test send, scheduling, immediate send, due-campaign start,
and fresh delivery rendering. The system does not silently borrow another
website's explicit family.

Rendering sanitizes editable campaign content and generates immutable rendering
snapshots at the existing campaign boundary. Campaign HTML contains one
Mailtrap `__unsubscribe_url__` placeholder; Mailtrap replaces it for Bulk
delivery.

## Ownership

- Family registry and validation: `apps/newsletter/email_templates.py`
- Sanitization, snapshots, HTML/plain rendering: `email_rendering.py`
- Shared fragments: `apps/newsletter/templates/newsletter/email/`
- Site-owned families: each website app's `newsletter/email/` templates
- Admin status/preview: `apps/newsletter/admin.py`

## Locale

Email content is currently English. Public Product newsletter pages follow the
active supported locale, but the administrator's active language does not
select an email language. Template identity, editable campaign content, and
email locale are single-value current-state data.

## Tests

`tests/newsletter/test_email_templates.py` covers explicit families, shared
fallback, safe failures, preview privacy, current-family resolution,
fail-closed workflow entry points, Admin status/preview, and unsubscribe-link
contracts. Rendering and campaign integration also appear in
`test_services.py` and `test_admin.py`.

Provider delivery and final rendering in real email clients remain integration
checks for the host project.
