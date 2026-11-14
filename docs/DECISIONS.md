# InfraGuard — Engineering decisions

1. **Bash Agent / Python Master split.** Keep per-node checks lightweight and operationally transparent; Python owns authenticated receiver, storage and fleet coordination. Do not rewrite the Bash collectors without a separate design decision.
2. **Ed25519 identity and canonical messages.** Private signing key stays on Agent, registered public key on Master; never silently send unsigned data if signing fails.
3. **Observed node health is distinct from monitoring runtime health.** A critical network or service metric must not crash the Agent.
4. **HTTP failures should be nonfatal, internal pipeline failures visible.** Locally tested status 75; VM outage acceptance still pending.
5. **No implied offline replay.** Current logic attempts fresh diagnostics later; durable queue and retention are future work.
6. **Installer integrity and rollback before deployment.** Keep checksum-pinned builds, backups and non-destructive verification; do not deploy stale September remote artifacts.
7. **Preserve Git history and private visibility.** This docs-only branch intentionally avoids touching seven local-only November commits and uncommitted source/tests.
8. **Function-level code comments and break/fix tests.** Prefer focused Bash functions, isolated unit tests, signed integration tests and controlled VM recovery.
