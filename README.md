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
Reliable authenticated Agent heartbeat state: signed heartbeat → authentication → registry → liveness → transition event → no duplicate event.
