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

InfraGuard v0.3.0 — Agent/Master Runtime Integration and Installer Reliability.

Completed and verified:
- Authenticated Agent heartbeat and Master liveness processing.
- Shared diagnostic collection and reporting.
- Eight diagnostic categories delivered to Master.
- Persistent diagnostic storage and history.
- Agent and Master systemd service operation.
- Agent installer backup, rollback and recovery integration.
- Controlled Agent same-version upgrade on the Ubuntu test VM.

Current priorities:
- Installer resilience and failure-injection validation on disposable VMs.
- Automatic reboot and process-failure recovery.
- Master localhost diagnostics.
- Log rotation, retention and bounded message history.

Controlled remediation remains a future milestone.
