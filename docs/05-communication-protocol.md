# Communication Protocol

Current heartbeat canonical data:
```text
1|heartbeat|<message_id>|<agent_id>|<timestamp>|<hostname>|<agent_version>
```

The Agent signs the canonical bytes with ED25519.

Current transport:
```text
HTTP POST
Content-Type: application/json
/api/v1/messages
```

Master validates identity/message fields, loads the registered public key, reconstructs canonical bytes, verifies the signature, then updates state.

Protocol timestamps are UTC.
