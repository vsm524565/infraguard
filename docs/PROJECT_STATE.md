# InfraGuard — Project continuation checkpoint

**As of 2026-11-14.** This documentation branch contains a factual record, **not** the unpushed November source code.

## Identity and Git history

- Existing private repository: https://github.com/vsm524565/infraguard
- Default branch: main; development branch: feature/installer-hardening
- Old remote development tip before documentation branch: ed478b8bb2a594ab15ace94e27a1f2145c9af3cd (2026-09-19).
- Latest confirmed laptop HEAD: **8ee0d4a8a1a593c64a6bbd0d43cb0fbc7ab4a847**, feature/installer-hardening, **seven ahead of remote** (2026-11-14 terminal output).
- Laptop uncommitted files: agent/diagnostic.sh, agent/heartbeat.sh, agent/runtime.sh, agent/send_diagnostic.sh, agent/send_heartbeat.sh, agent/signing.sh, core/diagnostics.sh, transport/http.sh; untracked tests/test_agent_communication_resilience.sh and tests/test_agent_resilience_integration.sh; downloaded documentation ZIP/extracted folder.
- Git identity local-only: vsm524565 / vsm524565@gmail.com.
- **Do not reset, clean, force-push, or silently overwrite local changes.** The documentation-only GitHub branch does not mean the laptop is synchronized.

## Architecture

Bash Agent runs eight collectors and signs heartbeat/diagnostic JSON via Ed25519. Shared transport posts to Master Python HTTP receiver (port 8080, /api/v1/messages). Master validates registered key, updates liveness/event state, persists recent and historical results. systemd restarts unexpected failures and starts runtime on reboot. Agent and Master installation maintain recovery/rollback state.

## Verified and pending

| Feature | State |
|---|---|
| Eight categories, signed heartbeat/diagnostics, Agent enrollment, Master receiver/registry/liveness/history | IMPLEMENTED & VERIFIED in lab |
| Agent and Master reboot auto-recovery (2026-11-12) | IMPLEMENTED & VERIFIED in lab |
| Master installer rollback and integrity checks | IMPLEMENTED & VERIFIED in lab: six suites, 72/72 assertions; same-version upgrade |
| Agent timeout/nonfatal delivery patch, signing error propagation | IMPLEMENTED — NOT FULLY VERIFIED: laptop edits, local 10/10 + 8/8 tests, not deployed |
| Durable offline queue/replay; bounds on history; production TLS/alerting/UI/remediation | PLANNED |

## Historical critical incident and resolution

During the Master reboot the Agent exited with curl error 7 under Bash errexit, and systemd restarted it four times. On November 13–14 the laptop code added HTTP timeouts (5s connect, 15s total), classed recoverable delivery errors as status 75, explicitly propagated signing/collector faults, counted diagnostic delivery failures, and continued collecting eight categories despite Master outage. Test evidence: tests/test_agent_communication_resilience.sh **10/10** and tests/test_agent_resilience_integration.sh **8/8** using real temporary Ed25519 signing and mocked HTTP. No VM acceptance yet.

## Current engineering task

1. Review the actual laptop builder and installer (Agent dependencies, manifest/checksum pin, service-unit packaging).
2. Run existing five Agent suites plus the two new suites; capture full output.
3. Ensure no private credentials/keys/artifacts are staged; commit source/test changes separately from documentation.
4. Build checksum-pinned package and perform approved controlled Agent VM upgrade.
5. During a short automatically reversible Agent-to-Master-only outage, capture PID, NRestarts, signed delivery recovery, all eight categories, identity/key/config hashes, and validate internal failure remains fatal.
6. Record results; then update roadmap and docs. Only consider retention/self-healing later.

## Where to run things

**Developer workstation:** ~/projects/infraguard; shell tests and builders, no sudo. **Agent VM:** systemd infraguard-agent.service, config /etc/infraguard/agent.conf and key agent.key. **Master VM:** infraguard-master.service, master config /etc/infraguard-master/master.conf, state /var/lib/infraguard-master. Use sudo only for installation, service changes and protected files.

## Caution

The latest remote feature branch as previously inspected was from September, with stale packaging/docs. The laptop contains later working code, uncommitted tests, and additional source. This documentation branch must be applied through review/cherry-pick of its documentation commit onto the laptop branch, not by pulling this older branch over newer source.
