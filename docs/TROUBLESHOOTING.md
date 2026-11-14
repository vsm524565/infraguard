# InfraGuard — Observed troubleshooting

| Symptom | Evidence / cause | Resolution / verification |
|---|---|---|
| Agent exited when Master rebooted | curl exit 7 with Bash errexit; four systemd restarts | Implemented local status-75 recovery logic and 5s/15s HTTP timeouts; 18/18 local assertions; VM acceptance pending |
| Diagnostic send stopped future categories | Send was coupled to collection with errexit propagation | Explicit delivery failure accounting with continued eight-category collection; 8/8 real-signing integration |
| Signing function wrote message twice and printed two newlines | Intermediate manual edit inspected in terminal | Replaced with isolated temporary-file cleanup, single input write and newline, explicit OpenSSL error propagation |
| Signing/collector errors could be hidden in conditional contexts | Bash errexit disabled in functions called as if conditions | Explicit return checks; simulated collector failure returns 9; missing key blocks transmission |
| Legacy bootstrap wasn't checksum pinned | Older September remote source predates November hardening | Use latest laptop master and Agent installers; Master checksum/rollback accepted in lab |
| Master not listening | Check service state and port 8080 | systemctl show/status and ss; do not expose lab HTTP over untrusted network |
| CRITICAL network/failed service diagnostic | Health status describes the monitored node, not necessarily code failure | Inspect result component and metrics; continue authenticated reporting |

Read-only diagnostics:

~~~bash
# Agent VM, normal user
systemctl show infraguard-agent.service -p MainPID -p NRestarts -p ActiveState
journalctl -u infraguard-agent.service --no-pager -n 100
# Master VM, normal user
systemctl show infraguard-master.service -p MainPID -p NRestarts -p ActiveState
journalctl -u infraguard-master.service --no-pager -n 100
ss -ltn | grep ':8080'
~~~
