# Newsletter Admin Dashboard

The Newsletter dashboard is a private, read-oriented Django Admin page for
subscriber, campaign, delivery, and website-readiness triage. It links to the
existing model Admin pages for every mutation; the dashboard itself does not
send, retry, edit, or delete records.

## Routes and navigation

The shared `NewsletterDashboardAdminSiteMixin` registers the page in both
Admin namespaces:

- `/admin/newsletter/dashboard/`
- `/dev-admin/newsletter/dashboard/`

When the current user has relevant Newsletter access, Dashboard is the first
entry under the Newsletter Admin app. The project Admin welcome/attention area
can also link to it.

## Permissions and scope

Normal Django model permissions determine which dashboard sections and links a
staff user can see. Any relevant Newsletter view permission can open the page;
add-only access receives a limited recovery-oriented view without private
record summaries.

The optional `site` GET filter is restricted to Newsletter sites visible to the
current user. Invalid or unauthorized values produce a safe warning and do not
expand access. Aggregate queries and destination links use the same permission
scope.

The dashboard never shows subscriber email addresses. It exposes counts,
campaign subjects/status, delivery attention, and configuration readiness only
where the corresponding permissions allow them.

## Sections and states

- Subscriber totals and per-site status counts
- Recently updated campaigns with target and delivery summaries
- Queued and failed delivery attention, including affected campaigns
- Website readiness warnings for inactive, disabled, or invalid configuration

Each optional section can become unavailable independently while the rest of
the page remains usable. Failure to establish the visible-site boundary returns
a complete safe unavailable page with status `503`. The response is private,
non-cacheable, and noindex.

Empty datasets, permission-limited sections, invalid filters, partial database
failures, and complete failures have explicit server-rendered states.

## Implementation map

- Admin registration/navigation: `apps/newsletter/admin_site.py`
- Permissions, context, URLs, and view: `apps/newsletter/admin_views.py`
- Filter form: `NewsletterDashboardFilterForm` in `apps/newsletter/forms.py`
- Query summaries: dashboard dataclasses and selectors in
  `apps/newsletter/selectors.py`
- Template: `apps/newsletter/templates/admin/newsletter/dashboard.html`
- Styles: `apps/newsletter/static/newsletter/admin/dashboard.css`

## Tests

`tests/newsletter/test_admin_dashboard.py` covers both Admin namespaces,
permission combinations, navigation visibility, site scoping, subscriber and
campaign summaries, delivery attention, readiness warnings, links, empty
states, partial failures, complete failure, cache headers, and noindex behavior.

No Playwright test currently covers the dashboard's responsive layout or
keyboard flow; those remain browser-verification gaps.
