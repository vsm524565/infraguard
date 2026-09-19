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

## In Progress

- Agent diagnostic reporting to Master
- Production Master receiver/service integration

## Next

- Master localhost diagnostic integration
- Agent systemd service
- Master systemd service
- Automatic reboot recovery
- Process failure recovery
- Log rotation and retention
- Bounded message/audit history
- Controlled heartbeat logging

## Future

- External HTTP/DNS/TLS monitoring
- Correlation
- Alerting
- Production Master API
- Web UI
- Controlled remediation

Remediation remains intentionally later than observation, detection and correlation.
