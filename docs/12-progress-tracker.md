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
- [-] Production receiver/service integration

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
- [-] Agent diagnostic reporting to Master
- [ ] Master localhost diagnostic integration

## Runtime Reliability
- [ ] Agent systemd service
- [ ] Master systemd service
- [ ] Automatic startup after reboot
- [ ] Process failure recovery
- [ ] Reboot recovery verification
- [ ] Log rotation and retention
- [ ] Bounded message/audit history
- [ ] Controlled heartbeat logging

## Planned
- [ ] External HTTP/DNS/TLS monitoring
- [ ] Correlation
- [ ] Alerting
- [ ] Production Master API
- [ ] Web UI
- [ ] Controlled remediation

## Current Milestone
Shared Node Diagnostic Pipeline.

## Completed Milestones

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
