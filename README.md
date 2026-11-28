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
## Current Status (November 22, 2026)

**Pilot, not production-ready.** Agent 0.3.13 and Master 0.4.8 are lab-verified, but Agent and Master still talk plain HTTP: the enrollment token and metrics can be read on the network. Run it only on a trusted network until the security step of the 1.0 plan is done.

What works today:
- Agents on Ubuntu, Debian and AlmaLinux (SELinux enforcing) collect nine diagnostics, sign every message, and keep status changes while the Master is unreachable.
- Masters on Ubuntu and AlmaLinux (firewall opened by the installer) store results, track online/stale/offline, and send **Telegram alerts**: one alert and one resolved notice per problem, including results reported late after a Master outage. Setup is offered by the installer (`sudo infraguard-alerts setup | test | status`).
- The **operator view** lists the fleet, incidents and domains through a sandboxed local service. Root and members of `infraguard-operator` can acknowledge an active incident (Master 0.4.7) and close an incident with a reason (Master 0.4.8). Run `infraguard-operator incident ID` to get its revision, then `infraguard-operator acknowledge ID --revision REVISION` or `infraguard-operator close ID --revision REVISION --reason TEXT`. A closed incident stays listed while it is active and gets no reminders; a problem after its recovery opens a new incident. Silence remains planned.
- Transactional installers with rollback, reproducible SHA-256-verified packages.

Next: silence in the operator view, then security (TLS, enrollment, signed releases). The 1.0 plan, its order and what is deliberately left for later are in [`docs/11-roadmap.md`](docs/11-roadmap.md); progress is in [`docs/12-progress-tracker.md`](docs/12-progress-tracker.md).
