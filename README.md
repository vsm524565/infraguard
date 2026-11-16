# InfraGuard

Lightweight, secure infrastructure observability for Linux systems.

## North Star
Agent: **Observe → Collect → Package → Report**  
Master: **Receive → Store → Correlate → Alert**  
Future: **Diagnose → Controlled Remediation**

## Documentation Tree
```text
InfraGuard/
├── README.md
├── agent/
├── master/
├── protocol/
├── transport/
├── installer/
├── master-installer/
├── packaging/
└── docs/
    ├── 00-project-charter.md
    ├── 01-vision-and-mission.md
    ├── 02-architecture.md
    ├── 03-agent-architecture.md
    ├── 04-master-architecture.md
    ├── 05-communication-protocol.md
    ├── 06-security-model.md
    ├── 07-monitoring-and-observability.md
    ├── 08-installation-and-deployment.md
    ├── 09-development-workflow.md
    ├── 10-testing-strategy.md
    ├── 11-roadmap.md
    └── 12-progress-tracker.md
```
## Current Milestone

InfraGuard v0.3.0 — Runtime Reliability.

Completed:
- Authenticated Agent-to-Master communication.
- Eight-category diagnostic reporting and persistence.
- Agent and Master systemd service integration.
- Agent and Master installer transaction recovery.
- SHA-256 verified Master bootstrap and deployment.
- Controlled Agent and Master same-version upgrade acceptance.

Current focus:
- Automatic reboot recovery.
- Process-failure recovery.
- Log rotation and retention.
- Bounded diagnostic history.

Controlled remediation remains a future milestone.