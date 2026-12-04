# Panel domain Save (wiring checkpoint)

This checkpoint connects the Add domain wizard's **Save** to the [save backend](domain-setup-save.md) through the [authenticated panel](panel-authenticated-preview.md). It also adds a read of the saved configuration, so the Domains list can show configured domains that have no observation yet. It changes no crontab, sends no Telegram message, and is not packaged or installed. No runtime configuration file is edited.

| File | Purpose |
|---|---|
| `master/panel/domain_writes.py` | Path opt-in, request checks, envelope parsing, `save()` call, status mapping, configured-domains read |
| `master/panel/app.py` | `domain_config` / `domain_state_dir` settings, the `/api/v1/panel/...` routes and their check order |
| `master/panel/static/domain-save-client.js` | State and save client, request IDs, the fixed request body |
| `master/panel/static/domain-setup.js` | Save on Review: gating, retries, refusal messages |
| `master/panel/static/domains.js`, `panel.js` | Return to Domains after a save, and the "Awaiting first observation" overlay |
| `tests/test_panel_domain_save.py` | Live loopback panel, real backend and dispatcher, temporary paths only |

## Why Save is panel-local and not on the operator socket

The preview still goes through the operator socket (`PanelGateway`). The save does not. The panel process calls `domain_setup_save.save()` directly.

- **Actor.** The audit record must name the person who saved. Over the operator socket, the only authenticated identity is the socket peer's UID: the panel's service account, for every panel user. Passing the user name in the request would make the actor a field the caller writes, and the backend design forbids that. In the panel process the actor is built from the server-side session: `{"user": session.username, "uid": null, "via": "panel"}`. The request body has no actor field, and an `actor` key, like any unknown key, is refused (400).
- **Single machine.** For this checkpoint, the panel and the configuration are on the same Master. A direct call adds no new socket protocol, no new privileged endpoint and no upstream identity forwarding.
- **Cost.** The panel's account needs write access to the configuration's directory and to the state directory. Deployment and ownership are decided at packaging time (not here). The operator API stays read-only apart from the preview.

A later multi-host or privilege-separated design could move Save behind the operator API with an authenticated user assertion. Until then this is the smaller trusted surface.

## Opt-in configuration

Saving is **off** by default. To turn it on, the panel configuration names both paths:

```json
{ "domain_config": "/etc/infraguard/domains.json",
  "domain_state_dir": "/var/lib/infraguard/domain-setup" }
```

- Give both or neither. Each must be an absolute, normalized path (no `..`, `//` or trailing `/`), and `/` is refused. The configuration must not be inside the state directory. `load_config` refuses anything else.
- At start-up, the state directory and the configuration's directory must exist as real directories, not symbolic links. Nothing is created and nothing is derived from a request.
- When saving is off, `GET state` answers `saving: false` and every save is refused with `403 saving_disabled` (after the origin and CSRF checks, before the body is read).

## Routes

| Route | Checks, in order | Answer |
|---|---|---|
| `GET /api/v1/panel/domains/setup/state` | session → GET only → exact path, no query → no body | `{"api_version":"1","saving":true,"revision":3,"domains":["a.com","b.com"]}` |
| `POST /api/v1/panel/domains/setup/save` | session → exact `Origin` and `Sec-Fetch-Site` → one valid `X-CSRF-Token` → saving enabled → exact path, no query → no `Transfer-Encoding`, one `Content-Length` ≤ 17408 → `application/json` → body read through the deadline reader → envelope | see the table below |
| any other `/api/v1/panel/...` | session | 404 |

These are the preview's checks, in the preview's order. Every check before the body read uses headers only, so a refused request's body is never read, and the connection is closed after a bounded discard. The body is read through the same overall `BODY_DEADLINE` reader as the preview. A trickled body gets 408, and nothing is saved.

The state read returns the revision and the sorted, valid domain names (at most 500). It never returns the raw configuration: no schedules, markers or other fields. A configuration that cannot be read or parsed gives `503 config_unreadable`. A missing file is revision 0 with no domains.

Save body: exactly `{"request_id": "<16-64 [A-Za-z0-9_-]>", "expected_revision": <0..999999999>, "draft": {…wizard draft…}}`. Duplicate keys at any depth are refused, and so is an unknown key.

| Backend status | HTTP | `error.code` |
|---|---|---|
| `saved`, `duplicate` | 200 | none (`save.status` tells them apart) |
| `pending` | 202 | `commit_unconfirmed`, `audit_pending` |
| `invalid` (including Telegram) | 422 | `invalid_draft`; messages in `save.errors` per step |
| `conflict` | 409 | `stale_revision` (with `save.current_revision`), `domain_exists`, `request_reused` |
| `busy` | 503 + `Retry-After: 2` | `busy` |
| `unavailable` | 503 | backend code (`config_unreadable`, `audit_unavailable`, …) |
| unexpected exception | 500 | `save_failed` |

Every answer has `{"api_version":"1","save":{status, saved, code, message, errors, domain, revision, current_revision, audit}}`, plus `error` when nothing was saved. Each save is logged to stderr with its status, domain and user.

## Wizard flow

1. **Review** runs the preview (operator socket) and `GET state` in parallel. The revision read then is the review's **base revision**.
2. **Save** is shown only when the review is current (the draft has not changed since), valid, and the state read says `saving: true`. If not, Review explains why: saving is not enabled, it is the fixture preview, it is the read-only harness (404), or the state read failed.
3. The first click creates one attempt: a random 24-character request ID and the exact body string (`request_id`, the base revision, the reviewed draft JSON). Every retry of that attempt resends the same bytes.
4. Results:
   - **saved / duplicate.** The draft is cleared and the panel goes to `#/domains?limit=100`, filtered to the new domain, with a notice. If the user has left the wizard, the notice still waits on Domains.
   - **Uncertain** (no answer, an answer the panel cannot read, 202 pending, 503 busy or unavailable, 500). The attempt is kept and marked **unresolved**, and the button becomes **Retry save** with the same request. The backend's request journal answers `duplicate` instead of saving twice.
     - A re-review of the same draft keeps an unresolved attempt **even when the review reads a later revision**. That later revision may be the attempt's own save, whose answer was lost. Retry still sends the original body: the same request ID and the original `expected_revision`. The journal is checked before the revision, so the Master answers `duplicate` (at the revision it saved) and never saves the draft under a new ID. Save then says the retry was prepared at the original revision and that the configuration is now at the later one.
     - Editing the draft drops the binding, because a different draft is a different save.
     - A non-unresolved attempt is kept only for the same draft **and** the same base revision, as before.
   - **Final** (400, 401, 403, 409, 413, 415, 422). These are settled.
     - `stale_revision` shows the reviewed and current revisions.
     - `domain_exists` links to Domains: an earlier uncertain save may have landed.
     - `request_reused` asks for a new review.
     - 422 puts the messages on their wizard steps, like a preview.
     - 401 and 403 explain how to sign in again or reload.
     - **Review again** starts a fresh review, and with it a new request.
   - **Refusal after an uncertain try.** Once an attempt is unresolved, no later answer is shown as "Nothing was saved". Instead, every refusal says that an earlier try may have saved the domain, says to check Domains, and links to it.
     - The panel's own refusals (401, 403 including `saving_disabled`, 400, 413, 415) happen before the save backend sees the request. They do not settle the attempt. Retry save stays, with the same request, so the operator should sign in again and check Domains for the earlier save before starting a new one.
     - The backend's refusals (409, 422) settle the attempt. The operator then uses **Review again**, which starts a new request. If the earlier try did save the domain, the new request meets `domain_exists`, never a second save.
     - The 422 check runs before the journal lookup, and `request_reused` means the ID was committed. Neither proves that nothing was saved.
5. **Telegram is never silently dropped.** A Telegram draft can be previewed, and Review warns that the save will be refused. Save still sends it, and the backend's `notifications` refusal (422) is shown on the Notifications step.
6. A save request is never aborted by navigation. While it runs, steps, preview and discard are disabled.

## Domains overlay

The Domains list reads `GET state` alongside the observed list. Configured domains that are not in the observed list appear as rows with **Awaiting first observation**. Their names come from the configuration file, so they survive a reload. A row disappears once the operator API reports observations for that domain. The search box filters these rows too.

Absence is only provable on a complete list (first page, no next page). On a paged list, the overlay is not drawn. Instead, a note counts the configured domains not on the page and links to 100 per page. The dispatcher allows at most 20 domains, so the post-save view (`limit=100`) is always complete. If the state read fails, a note says only observed domains are shown. In fixture mode or the harness, nothing is shown.

## Read-only harness and fixture mode

`python3 -m tests.test_panel_gateway --serve` is unchanged. It has only the gateway, which answers `/api/v1/panel/...` with 404 or 405, so Review shows "not available from this page" and there is no Save. With `?fixture`, the save client answers `fixture` without any request.

## Known limits (deferred)

- **Ownership.** The panel's service account and the ownership of the configuration and state directories are decided at packaging.
- **Request IDs.** A request ID lives in page memory. A reload during an uncertain save loses it. The next review then meets `stale_revision` or `domain_exists` instead of a double save. Only the last attempt is held, so a save of an edited draft replaces an unresolved attempt for an earlier draft.
- **Wizard JavaScript tests.** The retry binding and refusal messages in `domain-setup.js` have no unit tests. Browser E2E covers them: drop a successful save response, run the preview again (at revision 1), then Retry save. The result must be `duplicate` at revision 1.
- **Journal retention.** Duplicate detection reads the backend's 1 MiB journal tail (see the backend's known limits).
- **Concurrency.** Save runs in the request thread for up to about 25 s (preview, lock wait, validate). The panel's 32-connection limit bounds how many run at once.
- **`app.py` size.** `app.py` is now 677 lines. The route logic lives in `domain_writes.py`. Splitting the HTTP handler is a later refactor.

## Tests

```bash
python3 -m unittest tests.test_panel_domain_save -v
python3 -m unittest tests.test_panel_auth tests.test_panel_setup_preview tests.test_domain_setup_save -v
```

The first suite covers:

- **Configuration:** opt-in and path rules, missing or linked directories, and the harness having no panel routes.
- **Refusals before the body with nothing written:** anonymous, cross-origin, missing or wrong CSRF, and saving disabled.
- **Request shape:** query, size, media type, `Transfer-Encoding`, method, unknown route, a malformed envelope (including an `actor` key and duplicate keys), and the trickled-body deadline.
- **Save outcomes:** saved, then duplicate, then listed, with the actor taken from the session.
- **The state read:** names only, never the raw configuration.
- **Conflicts:** `stale_revision`, `domain_exists` and `request_reused`, and two concurrent saves where one wins.
- **Unavailable and uncertain:** busy with `Retry-After`, pending then a retry with the same request, unreadable configuration, invalid and Telegram drafts (422), an unexpected backend failure (500, then a retry that saves), and the full status map.
