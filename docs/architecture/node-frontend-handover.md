# Node.js frontend transition

## Approved direction

Finish the current local setup using the existing panel. Move the frontend to a Node.js project during deployment preparation. Choose its framework and installation target at that stage.

The architecture is browser UI built with Node.js tooling → authenticated Python bridge → domain operations and Bash dispatcher. Python owns sessions, authorization, CSRF, validation, audit identity, configuration writes, and the operator API connection. Bash executes scheduled checks. Browser input never selects an executable or a file path.

## Baseline

Branch `feature/domain-setup-review-ui` at `8ece880` contains the verified prototype, Python API, authenticated preview, durable Save, and lifecycle tests. Full Python discovery passed 614 tests. The current browser UI lives in `master/panel/static/`. Its design and behavior provide the migration reference. The Node.js transition follows completion of the local setup.

## Frontend acceptance

- Domains combines search, the four-column monitoring list, and Add domain.
- Setup covers domain, per-check schedule overrides, optional notifications, and review.
- Review displays Python validation errors and next runs. Disabled checks have no next run.
- Save preserves the original request ID and payload across uncertain retries.
- Configured domains show Awaiting first observation until observations arrive.
- Sign-in, session expiry, CSRF failures, conflicts, and retry guidance remain usable.
- Telegram Save remains unavailable until its persistence contract is implemented.

## Claude Code prompt

> Outcome: migrate the current InfraGuard panel to a Node.js frontend while retaining the Python/Bash contracts.
> Baseline: inspect 8ece880, master/panel/static/, panel/app.py, panel_gateway.py, and the panel architecture docs.
> First confirm the frontend framework and package-manager convention from the owner's reference project. Do not infer a framework from Node.js alone.
> Propose disjoint frontend paths and any minimal bridge changes before implementation.
> Keep authentication, CSRF, audit actor, config persistence, and dispatcher calls in Python/Bash.
> Preserve the verified Domains/setup/save flow and original retry payloads.
> Verify using a frontend build, focused interaction tests, and real browser checks against temporary Python services. Run relevant Python regressions if bridge code changes.
> Return changed paths, commands, exact test results, and remaining issues.
> Installation target and service packaging follow frontend verification. No commit, push, merge, deployment, live configuration, or cron changes without approval.
