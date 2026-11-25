# Master Architecture

Responsibility: **Receive → Store → Correlate → Alert**

Current:
- enrollment
- registry
- public-key authentication
- heartbeat receiver
- fleet liveness
- current Agent status
- status transition events

Liveness:
- ≤120s: online
- >120s and ≤300s: stale
- >300s: offline
- invalid/future timestamp: unknown

Registry is current state. Event logs are historical transitions.

`test_receiver.py` on port 8080 is a temporary integration receiver, not the final production API.

## Domain monitoring

The local domain watcher and the proposed Master integration are documented in the [domain monitoring architecture](architecture/domain-monitoring.md).
