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
- liveness can produce online→offline
- event history reflects meaningful transitions

Integration tests belong on the actual Agent/Master VMs.
