# Monitoring and Observability

Agent-side:
CPU, memory, disk, load, processes, services, network, ports, connectivity and system state.

Master-side:
external reachability, TCP, HTTP/HTTPS, DNS, TLS/certificates and response time.

Result model:
```text
metadata: component, timestamp, status
metrics: component-specific measurements
```

Collect diagnostics once and let multiple consumers use the same result.

Future SRE layer: SLOs, error budgets, anomaly detection, deduplication and dependency-aware correlation.
