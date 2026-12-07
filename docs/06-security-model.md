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

Agent-to-Master transport: HTTPS verified against an owner-provisioned
trust file (host name, exact certificate or private CA, and a mandatory
SPKI pin), root-controlled trust files, shared by every Agent path; plain HTTP only as an explicit lab
or migration setting, never as a fallback. Details, migration and
rotation: [Agent-to-Master TLS](architecture/agent-tls.md).

Future operation example:
```json
{"message_type":"operation_request","operation":"restart_service","target":"nginx"}
```
Operations must be authenticated, authorized, constrained and auditable.
