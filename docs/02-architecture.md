# Architecture

```text
CLIENT SERVER                         OUR ENVIRONMENT
┌──────────────────┐                 ┌──────────────────┐
│ InfraGuard Agent │ ── secure ────► │ InfraGuard Master│
│                  │                 │                  │
│ Diagnostics      │                 │ Receiver/API     │
│ Identity         │                 │ Registry         │
│ Heartbeat        │                 │ Liveness         │
│ Result Model     │                 │ Events           │
└──────────────────┘                 │ Correlation      │
                                     │ Alerts            │
                                     └────────┬─────────┘
                                              │
                                              ▼
                                           Web UI
                                           (future)
```

The Web UI communicates with the Master, never directly with Agents.

Current integration endpoint: Master `192.168.56.105:8080`, served by temporary `test_receiver.py`.

Result lifecycle:
Diagnostic → collect once → stable result → terminal / JSON / logger.
