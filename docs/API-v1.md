# API v1

Internal reference for authorised Assizio users and integrators. Reads accept the register session or a bearer
token that may read. Changes accept a bearer token only. All paths below are relative to `/api/v1`. Treat the
response as scoped to the caller. Never combine results from different identities or company selections.

## Routes

| Route | Use | Credential | Permission needed |
| --- | --- | --- | --- |
| `GET /assets` | List assets (page or cursor) | Session or token | `read` |
| `GET /assets/{asset_id}` | One asset, with its `ETag` | Session or token | `read` |
| `GET /contracts` | List open contracts and renewals (page or cursor) | Session or token | `read` |
| `GET /people` | List people (page or cursor) | Session or token | `read` |
| `GET /people/{person_id}` | One person | Session or token | `read` |
| `GET /suggestions` | List Governance Inbox findings (page or cursor) | Session or token | `read` |
| `GET /suggestions/{suggestion_id}` | One Governance Inbox finding | Session or token | `read` |
| `GET /identities` | List Non-Human Identities (Assizio Identity; page or cursor) | Session or token | `read` |
| `GET /identities/{identity_id}` | One Non-Human Identity with credentials & permissions (Assizio Identity) | Session or token | `read` |
| `GET /summary` | The counts Home shows | Session or token | `read` |
| `GET /people/{person_id}/access` | What one person's accounts can reach | Session or token | `read` |
| `GET /software` | Software catalogue products | Session or personal token | `read` |
| `GET /software/{product}/devices` | One product's devices and evidence | Session or personal token | `read` |
| `POST /assets` | Add an asset | Token only | `assets:create` |
| `PATCH /assets/{asset_id}` | Change an asset | Token only | `assets:update` |
| `POST /assets/{asset_id}/retire` | Retire an asset | Token only | `assets:retire` |
| `POST /requests` | Add a software request | Token only | `requests:create` |
| `POST /queries/run` | Run a structured asset or entity query (Assizio Intelligence) | Token only | `read` |
| `GET /coverage-policies` | List versioned 4-bucket coverage policies (Assizio Intelligence) | Session or token | `read` |
| `GET /coverage-policies/{policy_id}` | Evaluate one coverage policy with events and versions (Assizio Intelligence) | Session or token | `read` |

The `/api/v1/collector` routes are for on-site collectors, with their own credentials. They are not covered here.
Rate limits: the application sets no call limit on these routes. Assistant rate limits apply only to MCP calls.

## Authentication and access

Reads:

- Send the register session cookie or `Authorization: Bearer <token>`. If the header is present, only the token is
  checked. A bad, revoked or expired token, one owned by an inactive person, and one belonging to a disabled
  service account all return 401, even with a valid session cookie.
- The token must hold the `read` permission. A token made only to make changes returns 403 on reads.
- Staff accounts return 403. Viewer, Editor and Admin may read. A custom role needs the area of the route:
  Assets for assets, summary, suggestions and software, Contracts for contracts, People and teams for `/people`,
  Apps and agents (and Editor/Admin or custom `apps:view`) for `/identities`, and both Apps and agents and
  People and teams for account access. A service account is a Viewer or an Editor and has no tag limit.
- A token keeps to its owner's tag limit and role, read at each call. An asset outside the limit answers 404.

Changes:

- Send `Authorization: Bearer <token>`. A session cookie returns 401, so another site cannot make a signed-in
  browser change the register. These routes take no CSRF token.
- The token must hold the permission for the route (see the table above). Without it the answer is 403, for example
  `{"detail":"This token is not allowed to: add assets"}`.
- A person's token also needs its owner to be an Editor or Admin now, or a custom role that may edit the area
  (Assets for assets, Software requests for requests). Otherwise 403 `The token's owner can no longer make changes`.
- A service account's token acts with the account's own role, not its issuer's. Only an Editor account may make
  changes. A Viewer account returns 403 `The service account's role cannot make changes`.
- Moving an asset into or out of Retired, Disposed or Lost / stolen also needs `assets:retire`, whichever route does
  it, including `POST /assets` with such a stage. Without it the answer is 403 `This token is not allowed to retire
  assets, or bring retired ones back.` and nothing is stored.
- Every change is audited with the actor `api token <name> (<owner email>)`, or
  `api token <name> (service account <account name>)`.
- Company (3.19.1, #851): the body never chooses the company. An asset added through the API joins the company of
  the token's owner. An asset of another company is not found when it is read, changed or retired by its id (404). A service account with no
  company reads no assets: its lists are empty, its totals are zero and an asset's id returns 404, also in a register with one company
  (#1008). It returns 403 on `POST /assets` once the register has two companies. An Owner allocates it to a company.

## Lists and Cursor Pagination

Send `GET /assets?page=1&limit=2` or `GET /contracts?page=1&limit=2`. The defaults are page 1 and
100 items. The server raises smaller values to 1 and caps the limit at 500. Use the returned values.
For example, a projection of a first page with three matches looks like this.

```json
{"items":[{"id":17},{"id":42}],"page":1,"limit":2,"total":3}
```

The HTTP response includes `X-Next-Page: 2`. Repeat the same filters, including repeated keys,
with that page number. Stop when the header is absent. Direct callers can check `page * limit < total`.
An empty page has `items: []` and retains the filtered total, even beyond the last page.

### Cursor pagination (Wave 23, `v4.23.0`)

`/assets`, `/contracts`, `/people`, `/suggestions`, and `/identities` also support opaque HMAC-SHA256-signed
keyset cursor pagination. Start with `?cursor=&limit=100` (do not combine `page` and `cursor` — combining them
returns `400`).

```json
{"items":[{"id":17},{"id":42}],"limit":2,"next_cursor":"eyJ...","has_more":true}
```

Pass the returned `next_cursor` (also echoed in the `X-Next-Cursor` header) with the **exact same filter
parameters** to continue. Cursors bind the endpoint, sort specification, filter fingerprint, and caller scope
(user, company, and tag limit) under an HMAC-SHA256 signature; tampered, cross-endpoint, cross-caller, or
filter-mismatched cursors return `400`. Nullable sort keys (such as contract `end_date ASC NULLS LAST`)
paginate deterministically without skipping or duplicating rows.
These are live reads. Changes between requests can move records across page boundaries.

Assets sort by unique asset tag ascending. Contracts sort by end date ascending (undated last),
then name and ID ascending. A merged asset remains a retired record under its original ID.
`GET /assets/17` and matching lists retain `merged_into`, the replacement ID or null.
Fetch any replacement separately with the same permissions. A missing or inaccessible record
returns 404. Do not count the retired source as another active asset.

## Summary

`GET /summary` returns the counts Home shows, for the caller. Use a session or a token that may read. Viewers and
above may call it, and a custom role needs view on Assets. It has no parameters. The response is one object:

- Counts: `total`, `active`, `no_owner`, `unclassified`, `warranty_expired`, `warranty_due`, `support_expired`,
  `support_due`, `eol_passed`, `eol_due`, `review_overdue`, `review_due`, `discovered_untriaged`, `stale`,
  `renewals_overdue` and `renewals_due`. A role without contracts gets no renewal counts.
- Breakdowns, each a list of arrays: `by_category` and `by_stage` hold `[key, label, count]`, and
  `by_classification` holds `[label, count]`.

Asset counts keep to the caller's tag limit. Errors are 401 without a usable credential and 403 for Staff,
for a token that may not read, and for a custom role without view on Assets.

```json
{"total":120,"active":104,"no_owner":9,"renewals_due":3,"by_stage":[["in_use","In use",98]],"by_classification":[["Internal",70]]}
```

The example is abridged. The response carries every key listed above.

## Account access for a person

`GET /people/{person_id}/access` shows what one person's Microsoft 365 accounts can reach, from what the register
holds. It changes nothing in Microsoft 365.

- Use a session or a token that may read. The caller must be an Editor or Admin. A custom role needs view on both
  Apps and agents and People and teams. A Viewer returns 403 `Account access is for Editors and Admins`.
  A service account follows its own role: an Editor account may read it and a Viewer account may not.
- An unknown person returns 404 `Person not found`. From 3.19.1 (#851) a person of another company also returns
  404, unless the caller is an Owner.
- The response holds `person` (`id`, `name`, `email`), `checked_at`, `empty_means`, `changes_nothing`,
  `mailbox_delegation` and `sections`. The sections are `accounts`, `assets`, `roles`, `apps`, `mailboxes` and
  `sites`. Each has `title`, `state`, `note`, `total`, `truncated` and `rows`.
- `state` is `known`, `partial` or `not_collected`. An empty section means none only when its state is `known`.
  A section is cut at 200 rows and then has `truncated: true`.
- The assistant tools `person_access` and `get_person_access` answer for the same readers.

## Outbound Webhooks (Assizio Intelligence, `v4.23.0`)

Built-in Admins configure outbound HTTPS webhook subscriptions under **Settings → People and access → Outbound webhooks** (`/admin/webhooks`).

### Subscribed event types
- `asset.created`, `asset.updated`, `asset.merged`
- `finding.opened`, `finding.resolved`, `coverage.gap_opened`
- `offboarding.started`, `offboarding.completed`
- `reconciliation.dispute_opened`
- `webhook.test` (sent by the **Send test event** button)

### Delivery headers & HMAC-SHA256 verification
Every POST carries:
- `X-Assizio-Event`: event type string
- `X-Assizio-Delivery`: unique event ID (`evt_...`)
- `X-Assizio-Timestamp`: Unix epoch seconds string
- `X-Assizio-Signature-256`: `sha256=<hex>` computed as `HMAC_SHA256(signing_secret, f"{timestamp}.{raw_body}")`

Verify signatures using a constant-time comparison against the raw request bytes and reject stale timestamps (e.g. older than 5 minutes). Endpoints must use `https://` on publicly routable hosts; private/loopback/metadata IPs and HTTP 3xx redirects are refused. Failed deliveries retry with exponential backoff up to 5 attempts and delivery logs are pruned after 30 days.

## Making changes

Four routes make changes. All need a bearer token with the matching permission and an owner or account that may
make changes (see Authentication and access). The body of `POST /assets`, `PATCH /assets/{asset_id}` and
`POST /requests` is one JSON object. Its keys are the field names of the web form: the asset form for assets and
the software request form for requests.

- Values may be strings, numbers, `true` or `false`, `null`, or lists of strings. Any other type, more than 200
  fields, or a value over 20,000 characters returns 400 and names the field. So does an unknown field, `asset_tag`
  (the register allocates it) and, for a request, `asset_id`. A body that is not a JSON object returns 400.
- Asset bodies may also carry `stage_reason` (why the stage changes), the `detail_<key>` fields of the asset's
  category and the `custom_<key>` fields active for it.
- The values then go through the same checks as the web form. Refused values return 400 as
  `{"detail":"The values were refused.","errors":["Name is required."]}`. Nothing is stored.
- The response to a successful add or change is the asset as `GET /assets/{asset_id}` shows it.

### Add an asset

`POST /assets` needs `assets:create`. `name` and `category` are required. A body without a stage starts the asset
In use, and one without a currency uses GBP. It returns 201 with the asset, a `Location` header of
`/api/v1/assets/{id}` and the new `ETag`. A stage of Retired, Disposed or Lost / stolen also needs `assets:retire`.

```http
POST /api/v1/assets
Authorization: Bearer <token>
Content-Type: application/json

{"name":"Example laptop","category":"hardware","serial_number":"EX-0001"}
```

### Change an asset

`PATCH /assets/{asset_id}` needs `assets:update`. Send only the fields to change. The stored values fill in the
rest, and a change that alters nothing writes no audit entry. Send the revision you read in `If-Match`. The checks
run in this order:

1. An asset that does not exist, or that the owner may not see, returns 404 `Asset not found`.
2. An unknown field returns 400. An empty object returns 400 `Send at least one field to change.`
3. A missing `If-Match` header returns 428. A value that differs from the current `ETag` returns 412. Compare the
   value exactly, quotes included. A weak value such as `W/"..."` does not match.
4. Refused values return 400 with `errors`. A stage change that crosses into or out of an inactive stage needs
   `assets:retire` and otherwise returns 403.

Success returns 200 with the asset and the new `ETag`.

```http
PATCH /api/v1/assets/17
Authorization: Bearer <token>
If-Match: "<ETag from the last read>"
Content-Type: application/json

{"owner_group":"Example team"}
```

### Retire an asset

`POST /assets/{asset_id}/retire` needs `assets:retire` and takes no body. It sets the stage to Retired and records
the reason "Retired through the API" in the stage history. `If-Match` is optional here. When sent, a stale value
returns 412. An asset that is already retired returns 200 and changes nothing. Two cases return 400 with `errors`:
a device that is checked out (record its return first), and a stage that cannot move to Retired. The message names
the stages it can move to. A missing or inaccessible asset returns 404. Success returns 200 with the asset and
`ETag`.

### Add a software request

`POST /requests` needs `requests:create`. Only `application_name` is required. The other keys are the request
form's fields and review fields, such as `requester_email`, `supplier_id`, `needed_by` and
`review_secops_outcome`, without `asset_id`. It returns 201 with `{"id":5,"application_name":"Example app"}` and a
`Location` header of `/requests/{id}`. The module must be on: when Software requests is turned off in Settings,
Modules and modes, the answer is 403. Dates are `YYYY-MM-DD`. Refused values return 400 with `errors`, for
example a service desk ticket that is already recorded.

## Checking for changes

An authorised `GET /assets/{id}` returns the current revision in the `ETag` header. Keep its quotes.
Successful asset creation, update and retirement also return the new `ETag`. A token that may only make changes
cannot read, so it takes the `ETag` from the response to its own change.
For an authorised `PATCH`, send that value in `If-Match`. A missing revision returns 428. A stale
revision returns 412. Read the asset again and compare the changes before retrying.
The revision covers the asset, its tags, its suggestions and the stock-takes that list it, so a change to any of
them can make a revision stale.

## Errors

Use the HTTP status. A bad filter or body returns 400, missing or invalid authentication 401, insufficient access
or a missing permission 403, an unavailable record 404 and a disallowed method 405. A `PATCH` without `If-Match`
returns 428 and one with a stale value 412. For example, a missing asset returns
`{"detail":"Asset not found"}`. For mistyped parameters such as `?page=two`, 422 retains FastAPI's
validation list. Read the location and type, tolerating extra keys and localised messages.

```json
{"detail":[{"loc":["query","page"],"type":"int_parsing","msg":"Input should be a valid integer","input":"two"}]}
```

## Catalogue queries

[Illustrative paging fixture](../tests/test_api_v1.py) and [v1 response types](../app/platform/services/api_v1.py)
describe only the page envelope. The [catalogue query](../app/register/services/software_query.py),
[selection and device grouping](../app/register/services/software_views.py) and
[read routes](../app/register/routes/software.py) apply it to installed software.

Use an authorised asset reader. Service account tokens receive 403 on these endpoints.
The catalogue counts linked devices in the selected company and within the reader's permitted tags.
An empty tag scope returns no products. These reads exclude unmatched observations.

Use `GET /software?company_id=7&tab=discovered&page=1&limit=100` relative to `/api/v1`.
The default tab is `discovered`. The `approved` tab can include products with no observed devices.
Products sort by title and publisher, ignoring case, then by product key. Treat that key as opaque
and company-specific. The `devices` count is distinct. Several observations can refer to one device.

Use `GET /software/{product}/devices?company_id=7&version=2.1` for a product's devices.
This list sorts by asset tag, ignoring case, then asset ID. Each device includes its matching evidence.
The browser view is `/software/{product}?company_id=7` outside the API.

Both endpoints accept `version` as an exact source string. Omit it or leave it blank for all versions.
Use `unknown_version=1` for missing versions. On the product list, `product=<key>` selects one product.
Use each filter once. Repeated or unsupported keys, conflicting product keys and combining a specific
version with `unknown_version=1` return 400. A product outside the selected device view returns 404.
Keep the same filters between pages. Reuse the returned `comparison_at` to keep the same freshness
threshold. The register and access checks remain live.

Each product includes the effective company decision, sources, the distinct freshness states,
usage status and an internal URL to the same filtered evidence. For example, three tools
reporting the same installed product on one device give one item, one device and three
observations. Device counts apply per product. Adding them across products can count a
device twice. Use the devices endpoint for source dates, units and reporting periods.

The Installed software evidence report uses the discovered tab in the reader's own company
and the internal context. Neither an installation nor a recent import establishes activity. Missing activity gives
`Usage unknown`. A zero describes only the measured period.

The two endpoints accept these keys and no others: `expr`, `columns`, `company_id`, `context`, `delivery`, `tab`,
`q`, `publisher`, `version`, `unknown_version`, `source`, `decision`, `kind`, `device`, `freshness`, `new`,
`asset_id`, `comparison_at`, `product`, `page`, `limit`, `device_page`, `search`, `from_report`, `evidence_kind`,
`ai`, `purpose`, `tenant_id` and `workspace_id`. `search` applies to the devices endpoint only. The browser views
also use `device_page` and `from_report`.

The read-only assistant tool `query_software` is a separate, smaller interface to the same catalogue. Its schema
refuses every argument it does not list. It takes these arguments, all optional:

- Text, at most 200 characters each: `q`, `product`, `publisher`, `context`, `delivery`, `decision`, `version`,
  `source`, `kind`, `evidence_kind`, `freshness`, `comparison_at`, `device`, `purpose`, `tenant_id`,
  `workspace_id`, `ai` and `tab`.
- `expr`, the shared version 1 asset filter, from 1 to 6,000 characters.
- `asset_id`, a whole number from 1 to 2,147,483,647.
- `page` from 1 to 100,000 (default 1) and `limit` from 1 to 100 (default 25).

The tool does not take `company_id` (it always reads the reader's own company), `unknown_version`, `columns`,
`new`, `device_page`, `search` or `from_report`. It returns the full product row, with `total_count` and
`truncated` beside the page fields. It uses the same defaults as the API, so the default tab is `discovered`.
An argument that is not listed returns an `unknown_argument` error. Reuse the same `comparison_at` for later pages.

The optional `expr` parameter accepts the shared version 1 asset filter. It applies before
grouping devices or counting observations. Use `columns` with ordered, comma-separated
keys to request a narrower response. Omit `columns` for the full permitted response. An empty expression or
unsupported column returns HTTP 400.

On `GET /software`, `columns` takes these product keys. Each column is a key in the response item.

| Key | Page label | Holds |
| --- | --- | --- |
| `title` | Product | The product's title |
| `publisher` | Publisher (Operator for SaaS) | The publisher or operator |
| `decision` | Decision | The effective company decision outcome |
| `flags` | Flags | A list of `PII` and `AI`, only from facts the company recorded or the SaaS evidence reports |
| `people` | People | How many different people hold the product's devices (the assigned user, else the owner) |
| `devices` | Devices (Linked assets for SaaS) | The distinct device count |
| `review` | Review | The recorded next review date as `YYYY-MM-DD`, or an empty string |
| `observations` | Observations | The count of source rows |
| `sources` | Reporting sources | The sources that reported it |
| `usage` | Measured use | The usage status |
| `freshness` | Freshness | The distinct freshness states |

The browser page shows Product, Decision, Flags, People, Devices and Review unless the reader changes the columns.
The API returns every key unless `columns` is sent.

On `GET /software/{product}/devices`, `columns` takes `device` (the asset tag), `source`, `version`, `observed`,
`imported` and `freshness`. A device page retains one evidence array per device with the chosen fields on each
observation.

For each source, `source_evidence` pairs the observation and import timestamps of its
latest visible import for this product. A missing observation time stays null. These dates
describe the record. Only activity measurements describe use.

## Coverage policies (Assizio Intelligence)

Requires Assizio Intelligence and `see_reports` + `assets:view` (Viewers, Editors, Admins, or a matching custom role).
Tag-limited tokens see only counts, assets, and exception events within their permitted tags.

- `GET /coverage-policies` — Lists every coverage policy in the caller's company with its current version,
  four-bucket counts (`review_now`, `valid_exception`, `eligibility_unknown`, `outside_scope`),
  three-valued evidence freshness (`evidence_state`, `withholding_conclusions`), and `actionable_review_now`.
  Pass `?include_ids=1` to include scoped `bucket_asset_ids`.
- `GET /coverage-policies/{policy_id}` — Evaluates a single policy and returns its four-bucket counts,
  evidence freshness, chronological `membership_events`, and immutable `versions` history.
  Pass `?include_ids=1` to include scoped `bucket_asset_ids`.
- `GET /assets?coverage_policy_id={policy_id}&policy_bucket={bucket}` — Filters the Asset list API to the exact
  scoped asset set in one bucket (`review_now`, `valid_exception`, `eligibility_unknown`, or `outside_scope`)
  using the same evaluator as the Coverage Policies page, CSV export, and MCP `query_register`.

