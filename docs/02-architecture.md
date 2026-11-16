# Architecture
                         InfraGuard
                             │
              ┌──────────────┴──────────────┐
              │                             │
            Agent                         Master
              │                             │
      Shared Diagnostics             Shared Diagnostics
              │                             │
      CPU / Memory / Disk            CPU / Memory / Disk
      Processes / Services           Processes / Services
      Network / Connectivity         Network / Connectivity
      Ports                          Ports
              │                             │
       Agent Runtime                Master Control Plane
              │                     Registry / Auth
       Heartbeat / Report            Heartbeats / Liveness
              │                     Events / Fleet State
              │                             │
              └──────────────► Master ◄─────┘
                                    │
                                    ▼
                               Web UI / API
                                  (future)

## Core Architecture

InfraGuard uses a shared diagnostic capability for Linux infrastructure nodes.

The same diagnostic concepts are available to both Agents and the Master. The Master additionally operates the control plane responsible for authentication, registry management, heartbeat processing, liveness, events and fleet state.

The Master can therefore monitor its own localhost infrastructure while simultaneously monitoring remote Agents.

## Node Monitoring

A monitored node can expose:

- CPU
- Memory
- Disk
- Processes
- Services
- Network
- Connectivity
- Listening ports

Network discovery includes:

- multiple interfaces
- interface state
- multiple IPv4 addresses
- multiple IPv6 addresses
- IPv4 default route
- IPv6 default route
- private and virtual networks

An interface is not considered unhealthy merely because it does not provide Internet connectivity. Interface discovery, routing and external connectivity are separate diagnostic concerns.

## Result Lifecycle

```text
Diagnostic
    ↓
collect once
    ↓
stable result
    ├── terminal
    ├── JSON
    └── persistent logger
Consumers operate on the same collected result rather than independently repeating diagnostic commands.

Monitoring Reliability

Agent and Master runtime components are intended to operate as persistent system services.

The production runtime must:

start automatically after reboot
recover from process failure
preserve required state
resume reporting/receiving after reboot
avoid uncontrolled heartbeat logging
use bounded log retention
preserve meaningful historical events

These runtime reliability requirements are part of production hardening and are not yet fully implemented.

Master Control Plane

The current integration endpoint is a temporary test receiver at:

192.168.56.105:8080

The production Master API/receiver will replace the temporary test receiver.

The Web UI communicates with the Master and does not communicate directly with Agents.

Diagnostic and Monitoring Separation

InfraGuard distinguishes:

Node health — the infrastructure state of an Agent or Master host.
Monitoring health — the ability of runtime components to collect, authenticate and communicate monitoring data.
Fleet health — the aggregate state of monitored nodes.

This separation allows failures in an Agent, communication path or Master control plane to be investigated independently.