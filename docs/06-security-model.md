# Security Model

Principles:
- authenticate Agents before state updates
- protect private keys
- separate identity from authentication
- avoid arbitrary remote command execution
- use explicit allowlisted future operations
- retain audit history
- fail safely

Current authentication uses ED25519 signatures.

Future operation example:
```json
{"message_type":"operation_request","operation":"restart_service","target":"nginx"}
```
Operations must be authenticated, authorized, constrained and auditable.
