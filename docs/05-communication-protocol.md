# Communication Protocol

Current heartbeat canonical data:
```text
1|heartbeat|<message_id>|<agent_id>|<timestamp>|<hostname>|<agent_version>
```

Diagnostic result canonical data (protocol 1, and protocol 2 from Master 0.3.10, which adds a signed per-Agent `sequence`):
```text
1|diagnostic_result|<message_id>|<agent_id>|<timestamp>|<component>|<result_timestamp>|<status>|<metrics>
2|diagnostic_result|<message_id>|<agent_id>|<timestamp>|<sequence>|<component>|<result_timestamp>|<status>|<metrics>
```

The Agent signs the canonical bytes with ED25519.

Replay protection: protocol 1 messages must be within 5 minutes of the Master clock. Protocol 2 diagnostics must have a sequence greater than the last one stored for that Agent; they may then be up to 24 hours old (kept by the Agent while the Master was unreachable) and are stored as delayed. See `architecture/delayed-results.md`.

Current transport:
```text
HTTP POST
Content-Type: application/json
/api/v1/messages
```

Master validates identity/message fields, loads the registered public key, reconstructs canonical bytes, verifies the signature, then updates state.

Protocol timestamps are UTC.
