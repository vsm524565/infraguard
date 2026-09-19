# Testing Strategy

Layers:
1. Source syntax tests.
2. Package contents.
3. Installer normal/failure/rollback tests.
4. Agent/Master integration tests.

Current heartbeat acceptance:
- authenticated heartbeat accepted
- registry becomes online
- offline→online creates one event
- repeated online heartbeat creates no duplicate
- liveness can produce online→stale→offline
- offline→online recovery creates one event
- event history reflects meaningful transitions
- deterministic liveness boundary tests cover online/stale/offline/unknown
- Agent/Master lifecycle verified on actual VMs

Integration tests belong on the actual Agent/Master VMs.
