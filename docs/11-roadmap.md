# Roadmap

## Completed

- Foundation
- Agent identity and key management
- Authenticated Agent heartbeat
- Time synchronization
- Master enrollment and registry
- Public-key authentication
- Fleet liveness
- Status transition events
- Deterministic liveness testing
- Agent/Master VM integration verification
- Shared Node Diagnostic Pipeline
- CPU, memory, disk, process diagnostics
- Service, network, connectivity and port diagnostics
- Multi-interface IPv4/IPv6 network discovery
- Private/virtual network visibility
- Terminal, JSON and logging result consumers
- Agent diagnostic reporting to Master — integration verified.
- Master receiver running under systemd — integration verified.
- Agent systemd service — deployed and operational.
- Master systemd service — deployed and operational.
- Agent installer backup and rollback — local tests and successful upgrade verified.
- Master receiver and systemd service integration — VM verified.
- Master installer transactional recovery and rollback.
- Master bootstrap and installer SHA-256 package verification.
- Master installer regression — 72/72 assertions passed.
- Controlled Master v0.3.0 upgrade — VM acceptance passed.
- Post-upgrade Agent communication and diagnostic persistence verified.

## In Progress

- Runtime Reliability
  - Process-failure recovery verification.
  - Log rotation and retention.
  - Bounded diagnostic and audit history.

## Next

- Master localhost diagnostic integration.
- Automatic reboot recovery verification.
- Process-failure recovery verification.
- Real installer rollback failure-injection on disposable VMs.
- Log rotation and retention.
- Bounded message/audit history.
- Controlled heartbeat logging.

## Future

- External HTTP/DNS/TLS monitoring
- Correlation
- Alerting
- Production Master API
- Web UI
- Controlled remediation

Remediation remains intentionally later than observation, detection and correlation.
