# Progress Tracker

Legend: `[x]` complete, `[-]` in progress, `[ ]` planned.

## Foundation
- [x] Repository
- [x] Agent package
- [x] Master package
- [x] Installer
- [x] Package validation
- [x] Rollback
- [x] Automated package publishing

## Agent
- [x] Persistent identity
- [x] ED25519 keys
- [x] Heartbeat
- [x] Signed transport
- [x] UTC timestamps
- [x] Time synchronization
- [x] Agent runtime foundation

## Master
- [x] Enrollment
- [x] Registry
- [x] Public-key authentication
- [x] Heartbeat receiver
- [x] Fleet liveness
- [x] Status persistence
- [x] Status transition events
- [x] Event deduplication
- [x] Deterministic liveness tests
- [x] Agent/Master VM integration verification
- [x] Production receiver/service integration — operational on test VM.

## Diagnostics
- [x] CPU
- [x] Memory
- [x] Disk
- [x] Processes
- [x] Services
- [x] Network
- [x] Connectivity
- [x] Ports
- [x] Shared result model
- [x] Terminal formatter
- [x] JSON formatter
- [x] Persistent diagnostic logging
- [x] Multi-interface discovery
- [x] Multiple IPv4 address discovery
- [x] Multiple IPv6 address discovery
- [x] IPv4 default-route discovery
- [x] IPv6 default-route discovery
- [x] Private/virtual network discovery
- [x] Agent diagnostic reporting to Master — eight categories persisted.
- [ ] Master localhost diagnostic integration

## Runtime Reliability
- [x] Agent systemd service — installed, active and enabled.
- [x] Master systemd service — installed, active and receiving.
- [ ] Automatic startup after reboot — validation pending.
- [ ] Process failure recovery — validation pending.
- [ ] Reboot recovery verification.
- [ ] Log rotation and retention.
- [ ] Bounded message/audit history.
- [ ] Controlled heartbeat logging.

## Planned
- [ ] External HTTP/DNS/TLS monitoring
- [ ] Correlation
- [ ] Alerting
- [ ] Production Master API
- [ ] Web UI
- [ ] Controlled remediation

## Current Milestone

Runtime Reliability — Reboot Recovery, Process Failure Recovery and Log Retention.

## Completed Milestones

### Master Installer Transaction and Recovery — November 12, 2026

- [x] Master software backup and rollback.
- [x] External runtime backup and restoration.
- [x] Recovery manifest and SHA-256 verification.
- [x] Original systemd service-state restoration.
- [x] Fresh-install and upgrade failure handling.
- [x] Unsafe archive validation.
- [x] Bootstrap checksum verification before extraction.
- [x] Installer checksum verification before activation.
- [x] 72/72 local regression assertions passed.
- [x] Controlled same-version upgrade on Master VM.
- [x] Master service active and enabled after upgrade.
- [x] Agent-to-Master HTTP 200 communication verified.
- [x] Eight diagnostic categories retained.
- [x] Diagnostic history continued updating.
- [x] Existing recovery artifacts and backup preserved.

Validation environment:
- Master VM: 192.168.56.105
- Agent VM: 192.168.56.103
- InfraGuard version: 0.3.0

Remaining:
- Real failure-injection rollback on disposable VMs.
- Reboot recovery validation.
- Process-failure recovery validation.
- Log and diagnostic retention.

### Agent Installer Recovery and Runtime Integration — November 2026

- Agent software backup and rollback.
- External runtime configuration backup and restoration.
- Recovery manifest and SHA-256 integrity checks.
- Original systemd service-state restoration.
- Fresh-install failure handling.
- Package structure and unsafe archive validation.
- 51 regression/unit test cases passed.
- 5 installer integration scenarios passed.
- Controlled same-version upgrade completed on Agent VM.
- Existing Agent identity and configuration retained.
- Master received HTTP 200 messages after upgrade.
- Eight diagnostic categories persisted successfully.
- Post-upgrade Agent service health verified.

Remaining:
- Real rollback failure-injection on disposable VMs.
- Reboot and process-failure recovery testing.
- Master-side installer deployment validation.

### Reliable authenticated Agent heartbeat state
- Agent identity
- Agent key pair
- Authenticated heartbeat
- Master registry
- Online state
- Stale detection
- Offline detection
- Offline→online recovery
- Status transition events
- Event deduplication
- Deterministic liveness tests
- Agent/Master VM integration verification

### Shared Node Diagnostic Pipeline
- CPU, memory, disk and process diagnostics
- Service and network diagnostics
- Connectivity and listening-port diagnostics
- Shared result model
- Terminal, JSON and logging consumers
- Multi-interface IPv4/IPv6 discovery
- Private/virtual network visibility
- Complete local diagnostic verification

## Rule
Update this tracker whenever a meaningful milestone changes before the corresponding Git checkpoint.
