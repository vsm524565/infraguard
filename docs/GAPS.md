# InfraGuard deferred gaps

| Priority | Follow-up | Notes |
|---|---|---|
| LOW | Sync incident directories for alert-engine writes | The acknowledgement action syncs its directory. Evaluate crash-durability changes to the shared engine writer separately. |
| LOW | Reclaim crash-left incident staging files | Clean up only recognized staging files with the alert-engine lock held. |
| LOW | Rotate operator audit logs | Define retention, disk bounds and rotation under the same writer lock. |
| LOW | Correct 405 Allow for the acknowledgement route | Advertise POST for that resource when rejecting another method. |
| LOW | Observe engine scheduling under acknowledgement contention | The engine currently skips a tick when its nonblocking lock acquisition fails. Measure the effect of a held lock, including a five-second operator wait, before changing engine scheduling. |
| LOW | Validate ownership of existing custom state directories | Consider refusing directories not owned by `infraguard-master`, with a documented exception for empty root-owned paths. Cover populated system directories and linked ancestors without changing existing install policy in this release. |
| LOW | Retain recovery order for archived closed incidents | A delayed observation can open a fresh ID with an old observation time after the closed incident moves to history. Evaluate bounded per-key retention. |
| LOW | Decompose the alert engine | The module is 1,164 lines at close revision 2. Separate source ingestion, incident transitions and notification delivery in a dedicated refactor with behavior coverage. |
| MEDIUM | Sync domain notification removal before retiring the alert journal | The pending directory sits outside alerts/ and is skipped by the current sync pass. A power loss can restore an already queued or delivered notification. |
| LOW | Harden malformed alert journal diagnostics | Validate unexpected severity types and numeric timestamps before recovery so malformed entries get the normal refusal diagnostic. |
| LOW | Preview rejects schedules with no run in 100 days | Valid sparse schedules, such as February 29, may be refused when their next run is beyond the dispatcher preview horizon. |
| LOW | Check timezone data for the setup preview | Minimal hosts without system zoneinfo cannot preview schedules. Decide whether to add an installer dependency or report a specific prerequisite error. |
| LOW | Reject duplicate domain setup draft keys | JSON currently keeps the last value for duplicate fields. Align draft parsing with incident actions before exposing persistent setup. |
| LOW | Measure operator latency during schedule previews | The operator service handles one request at a time. A preview can occupy the service for up to its dispatcher time budget. |
| LOW | Bound total panel header-read time | The web service bounds each header receive and the complete request body. Add an overall header deadline before exposing the service beyond the local deployment. |
| LOW | Persist panel sign-in audit records | The panel currently logs sign-in outcomes to stderr. Define structured retention and access before adding configuration writes. |
| LOW | Define domain save journal retention and replay bounds | The backend recognizes request IDs in the last 1 MiB. Document and verify the retention policy before exposing Save in the panel. |
| LOW | Reclaim orphaned domain configuration staging files | Recovery avoids deleting staging files it does not own. Define a bounded cleanup procedure for files left by process termination. |
| LOW | Preserve uncertain Save Domain requests across reload | The wizard retains the exact request while the page is open. After reload, verify the domain in the list before starting another save. |
| LOW | Show configured domains across paginated observation results | The local list overlays unobserved domains when all observations fit on one page. A paginated view needs a server-side way to distinguish unseen observations from pending domains. |
| LOW | Bound domain edit request-ID replay like create | Update retries are matched within the journal's last 1 MiB (`JOURNAL_TAIL`), as for create. An older request ID is no longer recognized; covered by the journal retention follow-up above. |
| LOW | Keep hand formatting of edited domain configuration | An edit rewrites the file with two-space indentation and ASCII escapes. Values, key order and absent keys are preserved; whitespace and escape style are not. |
| LOW | Distinguish edit failures in the panel 500 body | An unexpected update exception answers `save_failed`, the same code as create. Consider `update_failed` once the UI needs to tell them apart. |
| LOW | Move panel domain routing out of app.py | `master/panel/app.py` is about 680 lines. Move `panel_api` routing into `domain_writes.py` in a dedicated refactor. |
| LOW | Make notification request-ID isolation two-way | Notification saves refuse request IDs found in the domain setup journal. Create and update do not read the notifications journal, so an ID first used for notifications can still be used once for a domain save. |
| LOW | Remove notification preferences of removed domains | Phase A keeps an entry when its domain leaves `domains.json`; reads and saves for that domain answer `domain_missing`. A future domain removal must take both locks and delete the entry. |
| LOW | Consider a keyed digest for notification retries | The audit digest is a SHA-256 over the settings, including a custom chat ID. Its readers can already read the store (same 0750 directory), so nothing new is exposed; key it if the journal is ever copied elsewhere. |
| LOW | Orphaned notification staging files | As for domain saves, a process killed between the temporary write and the replace leaves `.domain-notifications.json.save-*`; recovery does not delete files it does not own. |
| LOW | Disambiguate routes with the same masked ID | Two custom chats ending in the same four digits show as two `routes` rows with the same masked ID in the operator view. Per-domain delivery (B2) is attributed by full chat ID in memory, so the panel is not affected. |
| LOW | Burst limit for routed domain notes | Routed entries are never summarized. The dispatcher allows at most 20 domains, so a run queues at most a few per destination. |
| LOW | Keep domain_notifications.py under 400 lines | The shared store resolver took it to about 410 lines. Split validation from persistence in a later refactor. |
| LOW | Keep network failure detail without Telegram text | Delivery failures are logged as codes only, so `unreachable` no longer says whether DNS, routing or TLS failed. Add a safe classification of the local error if operators need it. |
| LOW | Interactive alert setup still prints Telegram's text | `infraguard-alerts setup` and `test` show Telegram's error text on the administrator's terminal. It is not logged or saved; review whether a migrated chat ID there needs masking. |
| LOW | Operator CLI command for the alerting status | `GET /api/v1/operator/alerting/status` (B2) is served by the operator API and shown in the panel; `infraguard-operator` has no command for it yet. Operators can read it over the socket. |
| LOW | A shared chat's failure state applies to every domain using it | Route state is kept per destination chat. A domain with nothing queued shows `failing` when another domain's entries to the same chat fail: accurate for the destination, not specific to the domain. |
| LOW | Global-queue delivery is per channel, not per domain | A domain routed to the global chat reports the global channel's state (B2). Global entries carry no domain, so `earlier_queued` never counts them, and a failure caused by another domain's note shows for every global domain. |
| LOW | Very large status files read as invalid | The projection refuses `channel-status.json` over 256 KiB (about 1,000 routes). With the 500-domain store limit this is not reachable today; a larger fleet needs a paged status. |
