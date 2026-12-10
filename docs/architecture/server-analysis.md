# Server analysis review (DSSA-informed onboarding)

Status: adapter/classifier (`master/server_analysis.py`), panel preview route
(`master/panel/server_analysis_api.py`) and the optional "Review a server first" step of Add Server
(`master/panel/static/server-analysis.js`, hooked into `add-server.js`). DSSA is a read-only input; no DSSA or Domain
Manager source is used or changed. Assessment and rationale: `work/dssa-onboarding/ASSESSMENT.md`.

## Input
An explicit `infraguard.server-analysis` v1 document a person pastes, built from a DSSA analysis: `source{kind:"dssa",label}`,
`os{id,version_id}`, `package_manager`, `init_system`, `panels[]`, `web_servers[{name,path?,version?,service_name?,service_state,exec_path?}]`,
`listeners[{port,bind,owner?{kind,unit?,exe?,confidence}}]`. Allowlist only (unknown fields are refused by name, never by value;
no credentials), at most 64 KiB, 8 web servers, 200 listeners. Sample: `tests/fixtures/dssa_analysis_111.json` (observed lab .111:
nginx.service for aaPanel, **no per-port owner data** (DSSA reports none), so the sole active candidate is inferred from its unit and port presence).

## Review (pure, no I/O, no lookups, no probes)
* **Blockers** (creation disabled): OS family not in `onboarding_os.OS_FAMILIES` (ubuntu, debian, almalinux); package manager not apt-get/dnf/yum
  (what `installer/install.sh detect_package_manager` accepts; the installer has no os-release or version gate); `init_system` not systemd.
* **Notes**: unusual package manager for the family; a release the pilot was not exercised on (Ubuntu 22.04 is allowed with this note);
  no/multiple/ambiguous active web server; ownership inferred or unknown; service binary differs from the PATH binary; port 80/443 attributed
  to another service; nothing on 80/443.
* **Active web server and ownership**: InfraGuard cannot verify which process holds a port; owner data is only what the pasted analysis
  reports. Tiers: `reported_confirmed` (the source says confirmed AND the claim is self-consistent: a listener on 80/443 names the unit, its
  executable equals the service executable, no other listener on that port names a different executable, no other web server is active),
  `inferred` (the sole active candidate has an active unit and a listener on 80/443; `attribution: inferred_from_unit_and_port`) and `unknown`
  (nothing on 80/443, or 80/443 attributed to a different unit). A confirmed claim that contradicts itself (matching unit but a different or missing
  executable, a competing listener owner, another active web server) is demoted to `inferred` with notes (`owner_executable_mismatch`,
  `owner_executable_unverifiable`, `competing_listener_owner`, `competing_web_server`, `confirmed_claim_demoted`). Every review row carries
  `verified: false` and the note `ownership_unverified`; the UI labels evidence "Reported confirmed · not verified by InfraGuard" / "Inferred · unverified"
  and refuses an answer claiming `verified: true`. Ties or contradictory owners between active servers are ambiguous, never guessed.
  aaPanel's own panel web server (port 28760) is an ordinary listener, not the site web server.
* Missing owner data stays `unknown`/`inferred`; nothing is promoted to `confirmed`. **No same-host matching** is done (no host key exists in
  DSSA reports).
* Output: `{valid, problems, review{label, os{id,version_id,family}, package_manager, init_system, panels, web_server, listeners[], blockers[],
  warnings[], ready, enrollment{os}|null}}`. `enrollment.os` is set only when ready.

## Route
`POST /api/v1/panel/onboarding/analysis/preview {analysis}`: panel-local, authenticated session, exact Origin and Sec-Fetch-Site, session CSRF token,
Content-Length framing and deadline body reader (`domain_writes.check_save`, body limit 65 KiB), no writes, independent of the saving switch.
200 with the review (blocked reviews are 200 with blockers), 422 `invalid_analysis` (no value echoed), 400/403/413/415 as the other panel POSTs, 500 `analysis_failed`.

## UI and handoff to existing enrollment
Add Server gets a collapsed optional section. Review shows verdict, blockers, notes, web server with evidence tier and a listener table. A ready review
offers "Use <OS> for enrollment", which only selects the OS in the existing form. A blocked review disables session creation until cleared. Creating
the session, the install command, the token box and polling to `reporting` (first accepted heartbeat) are the existing `add-server.js` code; the create
body is unchanged (`os`, `time_sync`, `replace`) and carries no analysis data. Manual Add Server without a review is unchanged. Installation is never
performed from the panel.
