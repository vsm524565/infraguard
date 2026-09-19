# Agent Architecture

Responsibility: **Observe → Collect → Package → Report**

Current components:
- persistent identity
- configuration
- ED25519 keypair
- heartbeat
- signed messages
- UTC timestamps
- runtime loop
- local diagnostics
- time synchronization bootstrap

Identity is persistent and not derived from hostname, IP or MAC.

The Agent uses an outbound channel to the Master. Future remediation must use explicit allowlisted operations, not arbitrary commands.
