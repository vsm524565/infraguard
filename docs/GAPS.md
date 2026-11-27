# InfraGuard deferred gaps

| Priority | Follow-up | Notes |
|---|---|---|
| LOW | Sync incident directories for alert-engine writes | The acknowledgement action syncs its directory. Evaluate crash-durability changes to the shared engine writer separately. |
| LOW | Reclaim crash-left incident staging files | Clean up only recognized staging files with the alert-engine lock held. |
| LOW | Rotate operator audit logs | Define retention, disk bounds and rotation under the same writer lock. |
| LOW | Correct 405 Allow for the acknowledgement route | Advertise POST for that resource when rejecting another method. |
| LOW | Observe engine scheduling under acknowledgement contention | The engine currently skips a tick when its nonblocking lock acquisition fails. Measure the effect of a held lock, including a five-second operator wait, before changing engine scheduling. |
| LOW | Validate ownership of existing custom state directories | Consider refusing directories not owned by `infraguard-master`, with a documented exception for empty root-owned paths. Cover populated system directories and linked ancestors without changing existing install policy in this release. |
