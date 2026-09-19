# Testing Strategy

Layers:
1. Source syntax tests.
2. Package contents.
3. Installer normal/failure/rollback tests.
4. Agent/Master integration tests.
5. Runtime persistence and recovery tests.

## Heartbeat Acceptance

- authenticated heartbeat accepted
- registry becomes online
- offline→online creates one event
- repeated online heartbeat creates no duplicate
- liveness can produce online→stale→offline
- offline→online recovery creates one event
- event history reflects meaningful transitions
- deterministic liveness boundary tests cover online/stale/offline/unknown
- Agent/Master lifecycle verified on actual VMs

## Diagnostic Acceptance

- CPU diagnostic produces a stable result
- memory diagnostic produces a stable result
- disk diagnostic produces a stable result
- process diagnostic produces a stable result
- service diagnostic produces a stable result
- network diagnostic produces a stable result
- connectivity diagnostic produces a stable result
- port diagnostic produces a stable result
- diagnostic data is collected once and reused by consumers
- terminal output consumes the result model
- JSON output consumes the result model
- persistent logging consumes the result model
- one run uses a shared timestamp
- multiple interfaces are discovered
- multiple IPv4 addresses are discovered
- multiple IPv6 addresses are discovered
- IPv4 and IPv6 default routes are discovered
- private and virtual interfaces remain visible
- Agent diagnostic reporting to Master is verified through integration testing
- Master localhost diagnostics use the shared diagnostic capability

## Runtime Reliability Acceptance

- Agent starts automatically through systemd
- Master starts automatically through systemd
- Agent resumes reporting after reboot
- Master resumes receiving after reboot
- runtime processes recover from failure
- heartbeat activity does not create uncontrolled logs
- logs have defined rotation and retention
- persistent state survives reboot
- meaningful status transitions remain available after restart
- received-message/audit history is bounded and operationally useful

Integration tests belong on the actual Agent/Master VMs.
