# InfraGuard Agent Protocol

## 1. Purpose

The InfraGuard Agent Protocol defines the communication contract between an InfraGuard Agent running on a client server and the InfraGuard Master running in the central environment.

The protocol is intentionally small and versioned so that it can evolve without unnecessarily complicating the Agent.

The Agent is responsible for:

- collecting local system information
- generating diagnostic results
- maintaining its local identity
- packaging results
- communicating with the Master

The Master is responsible for:

- authenticating Agents
- maintaining the Agent registry
- receiving Agent information
- storing historical state
- correlating observations
- generating alerts
- applying global policy

---

## 2. Design Principles

The protocol follows these principles:

1. Keep the protocol small and understandable.
2. Use explicit message types.
3. Version the protocol from the beginning.
4. Keep Agent identity independent from hostname, IP address, or operating-system user.
5. Never transmit the Agent private key.
6. Keep authentication separate from authorization.
7. Keep Agent permissions separate from Master permissions.
8. A compromised Agent must not automatically compromise other Agents.
9. Avoid arbitrary command execution.
10. Design for future extensibility without implementing unnecessary functionality today.

---

## 3. Protocol Version

Initial protocol version:

    1

Every message includes:

    protocol_version

Future incompatible protocol changes may introduce a new protocol version.

---

## 4. Common Message Envelope

All Agent-to-Master and Master-to-Agent messages use a common envelope.

Example:

```json
{
  "protocol_version": "1",
  "message_type": "heartbeat",
  "message_id": "unique-message-id",
  "agent_id": "b6bd9c1a-b3cc-4181-a643-3175c5703155",
  "timestamp": "2026-09-14T16:45:00Z",
  "payload": {}
}
