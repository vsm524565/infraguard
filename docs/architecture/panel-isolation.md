# Panel token isolation (Phase C)

Goal: the panel web process can never read the alerting bot token
(`/etc/infraguard-master/alerting.conf`, root:infraguard-master 0640) or the
alert engine's state (`/var/lib/infraguard-master/alerts/`: outbox, commit
records, `channel-status.json`). It gets runtime evidence only through the
operator API projection (B2, `GET /api/v1/operator/alerting/status`).

Add Server passes the short-lived Agent enrollment token through the panel once,
in the successful session creation response. The gateway marks onboarding
responses `Cache-Control: no-store`. Reads and cancellations omit the token, and
the panel keeps it out of the install command, URLs and browser storage. This
route uses the operator socket and needs no panel access to Master files.

Master 0.4.9 packages the panel. `install.sh --with-panel` provisions it
(account, groups, layout, TLS, `panel.json`, preference migration, units)
inside the Master installation transaction; it never enables or starts
`infraguard-panel.service`. Without `--with-panel` nothing panel-related is
created and the installation is unchanged.

| File | Role |
|---|---|
| `master/panel/isolation.py` | The startup check, plus `python3 master/panel/isolation.py` for host verification |
| `installer/panel_setup.sh` | `--with-panel` provisioning, migration, rollback (sourced by the Master installer) |
| `tests/test_master_panel_install.sh` | Offline installer tests (temporary root, command stand-ins) |
| `master/panel/app.py` | `serve` calls `isolation.enforce()` before it reads its configuration |
| `packaging/panel/infraguard-panel.service` | Panel unit (installed with `--with-panel`, never enabled) |
| `packaging/panel/infraguard-alerts.service.d/notifications.conf` | Alert engine drop-in (installed with `--with-panel`) |
| `tests/test_panel_isolation.py` | Logic, real EACCES, namespace and template tests |

## Startup check

`app.py serve` runs `isolation.enforce()` first: before the configuration,
credentials or TLS key are read and before the socket is bound. `hash-password`
does not run it. The check stops at the first failure. It prints
`panel: isolation check failed: <code> (<detail>)` to stderr and exits 2.
On success it prints `panel: isolation check passed`. The detail is an errno
name, a layout entry name or a fixed path, and never file contents.

After `load_config`, and still before the socket is bound,
`isolation.enforce_config(config)` exits 2 with `config_mismatch (<key>)`
unless `domain_config` is `/etc/infraguard-domains/domains.json` and
`domain_state_dir` is `/var/lib/infraguard-panel/domain-setup`, the paths
the layout check verified. Saving cannot be switched off by leaving them
out. The values themselves are never printed.

There is no bypass. `enforce()` takes no arguments and always checks the
production layout. The module reads no environment variable and parses no
options. Tests call `check(layout(etc, var_lib))` directly.

| Step | Passes when | Failure codes |
|---|---|---|
| 1. Identity | No real, effective or saved uid is 0. The effective account is exactly `infraguard-panel` and all three uids are its uid. No real, effective, saved, supplementary or account-primary gid is `infraguard-master`, and the account is not listed in that group. `CapEff`, `CapPrm` and `CapAmb` in `/proc/self/status` are all zero | `root_identity`, `identity_unresolved` (failed account or group lookup), `wrong_account`, `master_group_member`, `capabilities_present`, `capabilities_unresolved` |
| 2. Token | `os.open(token, O_RDONLY\|O_NONBLOCK\|O_NOCTTY\|O_CLOEXEC)` fails with **EACCES**. Links are followed, because the probe asks what this process could open | `token_readable` (the open succeeded; the fd is closed at once and nothing is read), `token_missing` (ENOENT, including a dangling link), `token_check_failed` (EPERM, ELOOP, ENOTDIR, EIO, any other errno) |
| 3. Secondary | The same probe of `alerts/` and `alerts/channel-status.json` fails with EACCES or ENOENT. ENOENT is allowed because the Master state directory may live elsewhere | `alerts_accessible`, `status_accessible`, `alerts_check_failed`, `status_check_failed` |
| 4. Layout | `lstat` (links refused) of each entry below. Type, owner, group and mode are checked; a file must have exactly one link. Missing optional files are allowed | `layout_missing`, `layout_invalid`, `layout_inconclusive`, `identity_unresolved` |
| 5. ACLs | No `system.posix_acl_access` entry beyond user::, group:: and other::, and no `system.posix_acl_default` at all. Checked on every parent of `/etc` and `/var/lib` (`/` included), on `/etc/infraguard-master`, on `/var/lib/infraguard-master` (may be absent) and on every layout entry | `acl_extended`, `acl_default`, `acl_unsupported` (no xattr or ACL support), `acl_inconclusive` (EACCES, a missing required path, a malformed value) |

Unexpected types: a FIFO token does not block (O_NONBLOCK) and fails as
`token_readable`. A directory that opens fails the same way. A socket fails
as `token_check_failed`. Layout entries that are links, the wrong type or
hard-linked fail as `layout_invalid`.

## Identity and access

| Account | Unit groups | Purpose |
|---|---|---|
| `infraguard-panel` (system, nologin, primary group `infraguard-panel`) | `SupplementaryGroups=infraguard-operator` in the panel unit only | Web process |
| `infraguard-master` (existing) | The alerts drop-in adds `infraguard-notify-read` for the alerts unit only | Alert engine; the operator API runs as the same user without this group |
| `infraguard-notify-read` (new group, no members) | — | Read and traverse access to the preferences store |

Host group memberships: none for `infraguard-panel`. Groups are granted per
unit, so the operator API never gets `infraguard-notify-read`.

| Path | Owner:group mode | Panel | Alerts | Operator API |
|---|---|---|---|---|
| `/etc/infraguard-master/` | infraguard-master:infraguard-master 0750 (unchanged) | EACCES | read | read |
| `…/alerting.conf` | root:infraguard-master 0640 (unchanged) | EACCES | read | read |
| `/var/lib/infraguard-master/` incl. `alerts/` | unchanged | EACCES | read/write | as today |
| `/run/infraguard-operator/operator.sock` | unchanged | connect (unit group) | — | owner |
| `/etc/infraguard-panel/` | root:infraguard-panel 0750 | read | EACCES | EACCES |
| `…/panel.json`, `…/credentials.json`, `…/tls.key` | root:infraguard-panel 0640; the certificate may be 0644 | read | EACCES | EACCES |
| `/var/lib/infraguard-panel/` | infraguard-panel:infraguard-notify-read 0710 | owner | traverse | EACCES |
| `…/domain-setup/` | infraguard-panel:infraguard-notify-read 0710 | owner | traverse | EACCES |
| `…/domain-setup.lock` | infraguard-panel:infraguard-panel 0600 or stricter | read/write | EACCES | EACCES |
| `…/domain-setup-audit.jsonl` | infraguard-panel:infraguard-panel 0640 or stricter | read/write | EACCES | EACCES |
| `…/domain-setup/notifications/` | infraguard-panel:infraguard-notify-read **2750** (setgid) | read/write | read, list | EACCES |
| `…/domain-notifications.json` | infraguard-panel:infraguard-notify-read 0640 (exact) | read/write | read | EACCES |
| `…/notifications.lock` | infraguard-panel:infraguard-notify-read 0600 or stricter | read/write | EACCES | EACCES |
| `…/notifications-audit.jsonl` | infraguard-panel:infraguard-notify-read 0640 or stricter | read/write | read | EACCES |
| `/etc/infraguard-domains/` | infraguard-panel:infraguard-domain-read **2750** (setgid) | owner | — | EACCES |
| `…/domains.json` | infraguard-panel:infraguard-domain-read 0644 or stricter | read/write | — | EACCES |

`infraguard-domain-read` has exactly one member: the local domain probe's
`infraguard-probe` account, added by `install-probe.sh --domains-dir
/etc/infraguard-domains` (explicitly; a probe on another host is never
repointed). The Master installer creates the group without members. The
domain configuration entries are optional in the startup check (a panel
host may have no local probe) but must be exact when present.

- **Writers.** The panel is the only writer of `domain-setup/`. The alerts
  drop-in also sets `ReadOnlyPaths=-/var/lib/infraguard-panel`. No directory
  is writable by both.
- **Inherited group.** The setgid bit gives new files in `notifications/`,
  including the atomic-save temporary file before its rename, the
  `infraguard-notify-read` group. `domain_notifications.py` is unchanged:
  it creates `notifications/` at 0750 only when the directory is missing.
  Provisioning must therefore create it first. A store directory created by
  the panel fails the check as `layout_invalid`.
- **Why groups and not ACLs.** A group survives atomic renames and backups.
  It is visible in `ls`, and a `chmod` does not silently change it through
  an ACL mask. Extended and default ACLs on this layout and its parents are
  therefore refused.

## Unit template hardening

`infraguard-panel.service` sets:
- **Identity:** `User`/`Group=infraguard-panel`, `SupplementaryGroups=infraguard-operator`,
  `NoNewPrivileges`, an empty `CapabilityBoundingSet=` and `AmbientCapabilities=`.
- **Restart:** `RestartPreventExitStatus=2`, so a failed check is not restarted in a loop.
- **File system:** `UMask=0027`, `ProtectSystem=strict`, with
  `ReadWritePaths=/var/lib/infraguard-panel/domain-setup` and
  `/etc/infraguard-domains` (the shared domain configuration).
  `InaccessiblePaths=-/etc/infraguard-master -/var/lib/infraguard-master`,
  `ProtectHome`, `PrivateTmp`, `PrivateDevices`.
- **Kernel and processes:** `ProtectKernelTunables`, `ProtectKernelModules`,
  `ProtectKernelLogs`, `ProtectControlGroups`, `ProtectClock`,
  `ProtectHostname`, `ProtectProc=invisible`.
- **Network:** `RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6`.
- **Other restrictions:** `RestrictNamespaces`, `RestrictRealtime`, `RestrictSUIDSGID`,
  `LockPersonality`, `MemoryDenyWriteExecute`, `SystemCallArchitectures=native`,
  `SystemCallFilter=@system-service`, `KeyringMode=private`, `RemoveIPC`.

`InaccessiblePaths` is defense in depth, not proof. Inside the unit it
makes the token probe answer EACCES whatever the host permissions are. The
underlying DAC isolation must therefore be verified outside the unit,
under the same identity (next section). `PrivateUsers` is not used, because
it would break the operator socket's group check.

## Provisioning (`install.sh --with-panel`)

```sh
sudo MASTER_PACKAGE_URL=… MASTER_PACKAGE_SHA256=… bash install-master.sh --with-panel \
     --panel-origin https://panel.example.com:8443 \
     --panel-tls-cert /root/panel.crt --panel-tls-key /root/panel.key
# The password is asked for (never an option). hash-password writes a
# private root:root 0600 file; the panel reads it as infraguard-panel:
sudo python3 /usr/local/lib/infraguard-master/master/panel/app.py hash-password \
     --credentials /etc/infraguard-panel/credentials.json
sudo chown root:infraguard-panel /etc/infraguard-panel/credentials.json
sudo chmod 0640 /etc/infraguard-panel/credentials.json
sudo setpriv --reuid=infraguard-panel --regid=infraguard-panel --clear-groups --no-new-privs \
     test -r /etc/infraguard-panel/credentials.json && echo 'credentials readable by the panel'
```

The installer prints these steps (with the configured path) while no
credentials file exists. A later `--with-panel` run also sets a root-only
credentials file at the packaged path to `root:infraguard-panel 0640`.

`--panel-origin` and the TLS pair are needed the first time only; later runs
keep `panel.json` (a different origin or listen address is refused: edit the
file instead) and replace the TLS copies only when both files are given
again. Passwords and tokens are never options. The steps, in order:

1. **Preflight** (before anything changes): commands, Python 3.8+, no active
   `infraguard-panel.service` and no running panel process, no link or wrong
   type at a layout path, TLS pair readable, PEM, key matching the
   certificate, an existing `infraguard-panel` account not in
   `infraguard-master`, and the migration sources (below). Credentials or
   TLS files an existing `panel.json` names outside `/etc/infraguard-panel`
   are used in place, never moved, re-owned or widened: they must be
   absolute regular files (not links) outside the trees the unit cannot see
   (`/root`, `/home`, `/run/user`, `/tmp`, `/var/tmp`, `/etc/infraguard-master`,
   `/var/lib/infraguard-master`), else the run is refused before any change.
2. **Provisioning lock** `/var/lib/infraguard-master-installer/panel-setup.lock`.
3. **Backup** under the installer's recovery root (`panel.*`): a copy of every
   existing file the step may change, and the owner, group and mode of every
   layout path, unit, drop-in and destination store entry.
4. **Quiesce**: the alerts timer is stopped and a running pass waited for;
   the Master installer's own step enables it again (or restores its
   recorded state on rollback).
5. **Identity**: groups `infraguard-panel`, `infraguard-notify-read`,
   `infraguard-domain-read` and the nologin system account, when missing.
6. **Layout, TLS, `panel.json`**: written through temporary files, validated
   with the packaged `app.load_config` and `isolation.check_config`. The files
   the panel opens at start (`panel.json`, `tls.key`, `credentials.json` when
   present: `root:infraguard-panel 0640`; `tls.crt`: 0644, or 0640/0440 kept)
   get that owner and mode even when an earlier, hand-installed copy was
   stricter: a root-only 0600 key or credentials file would stop the panel
   at its first start. Store files keep a stricter mode.
7. **Migration** (below).
8. **Units**: the panel unit and the alerts drop-in are installed and
   `systemctl daemon-reload` runs. The panel unit is not enabled or started.
9. **Labels** (SELinux hosts, left enforcing): `restorecon -R -F` on the
   panel paths, with the policy's default contexts; no `semanage fcontext`
   rules are added. **Verified compatibility (AlmaLinux 10.3, enforcing,
   throwaway guest):** first installation, rerun, migration from a
   hand-installed panel with an injected rollback, service start, sign-in,
   saves and atomic replaces, preference reads by the alert engine; every
   panel path keeps its default label (`restorecon -R -n -v` reports nothing)
   and no AVC, USER_AVC or SELINUX_ERR record appears from before the first
   installation to the end of the run. **Not confinement:** the panel runs as
   `unconfined_service_t`; SELinux does not restrict it. Token isolation rests
   on DAC and the unit sandbox above. AlmaLinux 9 is not guest-verified.
10. **Verification**: every layout entry's type, owner, group and mode, the
    fixed `panel.json` paths, the paths named by the units, the startup
    check run under `setpriv` as `infraguard-panel` (token EACCES, layout, ACLs),
    and a read check: every file `panel.json` names for start (configuration,
    certificate, key, credentials when present, custom paths included) is
    opened read-only as `infraguard-panel`. An unreadable one fails the
    installation, named, and the rollback restores the earlier owners and modes.

Any failure runs the Master rollback, which restores the backed-up files,
owners and modes and removes what was created. Created accounts and groups
are kept, the source store is never touched, and the backup is kept.
This is a sequence of individually backed-up changes, not one atomic step.

### Moving an existing preference store

Sources: the `domain_state_dir` of an existing `panel.json`, and
`<master_state>/domain-setup` (the alert engine's default before 0.4.9).
Two different existing sources, a source next to an already populated
`/var/lib/infraguard-panel/domain-setup`, an unknown file in a store, a store
with saves but no known `domain_config`, or two different `domains.json`
files are refused: nothing is chosen silently.

The store is copied with its `domain-setup.lock` and `notifications.lock`
held, so no save runs meanwhile: the journals, locks and the preferences file
move together (leftover `.save-*` temporary files do not). Open intents are
carried over as they are; they are resolved by content (`config_sha256`), and
the old `domain_config` is copied to `/etc/infraguard-domains/domains.json`
under the same locks, so they resolve exactly as before. The copy is staged
beside the destination, compared byte for byte, given the layout's owners and
modes, and renamed into place. A staging directory left by an interrupted run
is removed on the next run.

Before copying, with the locks held, the whole source store (leftover
temporary files included) and the old `domain_config` are copied into the
transaction backup and verified against a manifest of every entry's type,
mode, path and SHA-256 taken under the same locks. After a successful
migration this backup (directory 0700, under
`/var/lib/infraguard-master-installer/recovery/panel.*`, with the owner and
mode records and a `migration` record) is **kept**; remove it when no longer
needed. The old store is deleted at the very end only if, with both locks
taken again, it still matches that manifest and the backup still verifies.
A write after the copy, a held lock or anything unverifiable keeps the old
store and the backup, and the installer prints a warning naming both: the
installation still succeeds, and the late write is left for the operator to
reconcile, never discarded. To recover a deleted store, copy the backup's
`source/` back (`cp -a`). The old `domains.json` is always kept (other
readers may use it).

## Host verification (read-only)

```sh
id infraguard-panel                     # no infraguard-master
getent group infraguard-master          # infraguard-panel not listed
setpriv --reuid=infraguard-panel --regid=infraguard-panel \
        --groups=infraguard-operator --bounding-set=-all --no-new-privs \
        /usr/bin/python3 -I /usr/local/lib/infraguard-master/master/panel/isolation.py
setpriv --reuid=infraguard-panel --regid=infraguard-panel --clear-groups --no-new-privs \
        sh -c 'for f in panel.json tls.crt tls.key credentials.json; do test -r /etc/infraguard-panel/$f || echo "unreadable: $f"; done'
getfacl -p /etc/infraguard-master /var/lib/infraguard-panel/domain-setup/notifications
systemd-analyze security infraguard-panel.service
```

Run as root, the `setpriv` line checks the DAC layout outside the unit's
`InaccessiblePaths`. It exits 0 and prints `isolation check passed` only
when everything above holds.

## Tests and limits

`python3 -m unittest tests.test_panel_isolation -v`:
- **Logic:** errno, ACL and layout mapping with patched calls. It proves
  the decision logic only.
- **Real EACCES as the unprivileged runner:** a 0000 file and a 0000
  directory. Skipped when the tests run as root.
- **Namespace:** `unshare --map-auto --map-root-user --mount` with a
  bind-mounted passwd and group, and `setpriv` for each identity. The
  kernel enforces DAC and ACLs. It covers:
  - 24 check scenarios (identity, token, links, FIFO, secondary, ACL, layout);
  - the access matrix for panel, alerts, operator API and an outsider;
  - each identity's effective uids, gids, groups and capabilities;
  - the unpatched production check.

  When the tools, subordinate ids or user namespaces are missing, the class
  is skipped with the reason.
- **Templates:** directive assertions and `systemd-analyze verify`, offline.

`bash tests/test_master_panel_install.sh` runs the setup against a temporary
root with stand-ins for accounts, ownership, systemd, SELinux tools and the
privileged check: fresh install, rerun, preserved settings, refused inputs,
migration cases, failure injected before and after every stage with exact
rollback, and consistency of the installer's layout with this module.

What the tests do not prove: the namespace runs on tmpfs, with no systemd,
SELinux or AppArmor and no real host accounts. Real-host behaviour depends
on provisioning and is confirmed by the host verification above.
