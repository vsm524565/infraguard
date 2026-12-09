

Status: backend only (`master/domain_import.py`). No route, panel or UI yet; Domain Manager import,
domain removal and DSSA-assisted installation are out of scope.

## Source
DSSA is a read-only data source and its reports carry **no site or domain list** (checked: no
`server_name`/vhost/domain field in the discovery scripts, `report_view.py` or the aaPanel definition).
The input is therefore an InfraGuard-owned, explicit, normalized document the caller supplies:

    {"schema": "infraguard.domain-inventory", "schema_version": 1,
     "source": {"kind": "aapanel", "label": "dssa-lab-111"},
     "sites": [{"name": "site.com", "aliases": ["www.site.com"]}]}

Allowlist only (unknown fields are refused by name, never value, so a credential field cannot slip in).
Limits: 64 KiB is the caller's body cap; 200 sites, 20 aliases each, 100 selected. Nothing is discovered,
resolved or probed: preview makes no network call, spawns no process and takes no lock.
Samples: `aapanel_inventory_111_example.json` (accepted: lab .111 static bindings `example.com` +
`www.example.com`, reached only through a local `--resolve`, never resolved or probed by InfraGuard),
`aapanel_inventory_111.json` (rejected: `igr-tenant.example.test` + `www.`; `igr-aapanel.example.com` is
rejected the same way, single-label rule) and `aapanel_inventory_111_com.json` (a `.com` mirror with an alias, a duplicate, a subdomain
and a wildcard).

## Items
One item per apex; `www.<apex>` folds into it and sets `include_www`. Each item is checked with
`domain_setup.normalize` (the wizard's rules), so **only single-label `.com` names are accepted**. The
observed lab site `igr-tenant.example.test` is reported `invalid` (not `.com`); this is deliberate and
unchanged. Status: `new`, `already_present`, `invalid` (with the wizard's messages). Names that are not
plain host text (wildcards, spaces, non-ASCII) are counted in `ignored_hostnames`, never echoed.

## Bulk add
`bulk_add(inventory, selected, config_path, state_dir, actor, request_id)` runs one transaction under
`domain-setup.lock` with the same journal and dispatcher `validate` as save/update. It adds selected,
valid, absent domains with default checks, **without an expected revision** (create-if-absent): one new
revision per import that adds something; nothing is written, no intent journaled, when nothing is new.
Existing entries, schedules, the saved timezone, notification files and history are untouched.
Journal records carry `op: "import"` and the added `domains`. A repeated request ID with the same
selection and actor answers `duplicate`; with another selection or actor, `conflict/request_reused`.
Statuses: saved, unchanged, duplicate, invalid, conflict, busy, unavailable, pending. Crash recovery is
the shared `_recover`.

## Request identity (review fix)
The request digest covers every selected name in order with its fate from the inventory alone
(`unknown`, `invalid`, or `valid` + `include_www`), never the saved file, so adding an unknown or
invalid name to a committed selection is `request_reused`, not a replay. Selected strings must be
plain host text of at most 253 characters (else `invalid_selection`, nothing echoed); a selection that
is not in the inventory is reported as a row with `domain: null` and is never echoed or journaled. A
saved entry that is not an object with a text `domain` makes the file unreadable (`config_unreadable`):
nothing is merged and nothing is written.

## Panel routes (`master/panel/domain_import_api.py`)
Panel-local like the domain save (authenticated session, exact Origin and Sec-Fetch-Site, session CSRF
token, Content-Length framing, deadline body reader, `domain_writes.check_save` with the import size);
off when `domain_config` is unset (403 `saving_disabled`). The actor is the signed-in user, never a field.

    POST /api/v1/panel/domains/import/preview   {inventory}                       -> 200 import.status "preview"
    POST /api/v1/panel/domains/import/add       {request_id, inventory, selected} -> 200 saved|duplicate|unchanged

Body limit 64 KiB + 100 x 260 B + 2 KiB. Answers are `{"api_version":"1","import":{status, saved, code,
message, problems, items, revision, audit, counts, ignored_hostnames}}`, plus `error {code, message}`
unless status is preview/saved/duplicate/unchanged. HTTP: invalid 422, conflict 409, busy 503 (Retry-After),
unavailable 503, pending 202, unexpected exception 500 `import_failed`. Items: `new|already_present|invalid`
in a preview, `added|already_present|invalid` after an add.

## UI (`#/domains/import`)
`domain-import-client.js` (strict answer reader) and `domain-import.js`: paste the inventory JSON, Preview,
select new accepted rows (all preselected, at most 100), Add. The add body (and request ID) is built once per
selection and resent byte for byte on retry; a changed selection starts a new request. Messages come from
codes. Entry point: "Import from inventory" beside "Add domain" on Domains.
