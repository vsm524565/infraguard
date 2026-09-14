# InfraGuard Agent Identity

## Purpose

The InfraGuard Agent requires a stable identity so the central Master
can distinguish one agent installation from another.

Agent identity is independent of hostname, IP address, and network
location.

The identity is intended to remain stable across:

- system reboots
- hostname changes
- IP address changes
- network changes
- agent process restarts
- agent software upgrades

---

## Identity Fields

Each agent reports the following identity information:

### agent_id

A persistent unique identifier assigned to the agent installation.

The agent_id is the primary identifier used by the Master.

The agent_id must not be derived from:

- hostname
- IP address
- MAC address
- current network configuration

The agent_id is generated once and persisted locally.

---

### hostname

The current hostname of the server running the agent.

Hostname is informational and may change during the lifetime of the
agent.

The Master must not use hostname as the primary identity of an agent.

---

### agent_version

The version of the InfraGuard Agent implementation currently running.

This allows the Master to determine which agent capabilities and
protocol version are available.

---

## Example Identity

```text
agent_id:       8f7c2c5e-...
hostname:       web01
agent_version:  0.3.0
