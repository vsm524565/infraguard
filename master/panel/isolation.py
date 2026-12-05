#!/usr/bin/env python3
"""Panel token isolation: the fail-closed startup check (Phase C).

    python3 master/panel/isolation.py    # the same check; prints the result

`app.py serve` calls enforce() before it reads its configuration,
credentials or TLS key. The check proves, under the panel's effective
identity, that the alerting bot token cannot be opened. Checks, in order:

1. identity  no uid is 0; the account is exactly infraguard-panel; no
             real, effective, saved, supplementary or account-primary gid
             is infraguard-master, and the account is not listed in that
             group; CapEff, CapPrm and CapAmb are all zero.
2. token     os.open of the token file (following links, non-blocking,
             no controlling tty). Only EACCES passes. A successful open
             is closed at once, without reading, and fails.
3. secondary the alert state directory and channel-status.json. EACCES or
             ENOENT pass (the state directory may live elsewhere); an
             open that succeeds fails.
4. layout    the provisioned panel paths: type (lstat, links refused),
             owner, group and mode. Provisioning creates them; this
             module creates nothing. The shared domain configuration
             (/etc/infraguard-domains) is checked when it exists.
5. acl       no extended access ACL and no default ACL on the relevant
             parents and the layout. Unsupported or inconclusive
             inspection fails.

Any failure prints one line, a stable code and a non-secret detail (an
errno name, an entry name or a fixed path), and exits 2. After the
configuration is read, check_config() also refuses a panel.json whose
domain_config or domain_state_dir differs from this layout. There is no
environment variable, option or argument that skips or redirects the
production check: tests call check() with their own layout().
Contract: docs/architecture/panel-isolation.md.
"""

import errno
import grp
import os
import pwd
import stat
import struct
import sys
from collections import namedtuple

PANEL_USER = "infraguard-panel"
PANEL_GROUP = "infraguard-panel"
MASTER_GROUP = "infraguard-master"
NOTIFY_GROUP = "infraguard-notify-read"
DOMAIN_READ_GROUP = "infraguard-domain-read"   # the panel's domain configuration readers
EXIT_CODE = 2

PROBE_FLAGS = os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY | os.O_CLOEXEC
CAPABILITY_KEYS = ("CapEff", "CapPrm", "CapAmb")
STATUS_FILE = "/proc/self/status"

ACL_ACCESS = "system.posix_acl_access"
ACL_DEFAULT = "system.posix_acl_default"
ACL_VERSION = 2
ACL_BASE_TAGS = {0x01, 0x04, 0x20}     # user::, group::, other::
UNSUPPORTED = {errno.EOPNOTSUPP, getattr(errno, "ENOTSUP", errno.EOPNOTSUPP)}

Entry = namedtuple("Entry", "name path kind owner group mode exact optional")
Layout = namedtuple("Layout", "token alerts status acl_paths entries domain_config domain_state")


def _ancestors(path):
    """`path` and every parent up to /, outermost first."""
    path = os.path.normpath(path)
    chain = [path]
    while path != os.path.dirname(path):
        path = os.path.dirname(path)
        chain.append(path)
    return chain[::-1]


def layout(etc="/etc", var_lib="/var/lib"):
    """The production layout under these roots. Tests pass temporary roots."""
    join = os.path.join
    master_conf = join(etc, "infraguard-master")
    master_state = join(var_lib, "infraguard-master")
    panel_state = join(var_lib, "infraguard-panel")
    setup = join(panel_state, "domain-setup")
    notes = join(setup, "notifications")
    domains = join(etc, "infraguard-domains")
    entries = (
        Entry("panel_config", join(etc, "infraguard-panel"), "dir", "root", PANEL_GROUP,
              0o750, True, False),
        Entry("panel_state", panel_state, "dir", PANEL_USER, NOTIFY_GROUP, 0o710, True, False),
        Entry("setup", setup, "dir", PANEL_USER, NOTIFY_GROUP, 0o710, True, False),
        Entry("setup_lock", join(setup, "domain-setup.lock"), "file", PANEL_USER, PANEL_GROUP,
              0o600, False, True),
        Entry("setup_journal", join(setup, "domain-setup-audit.jsonl"), "file", PANEL_USER,
              PANEL_GROUP, 0o640, False, True),
        Entry("notifications", notes, "dir", PANEL_USER, NOTIFY_GROUP, 0o2750, True, False),
        Entry("preferences", join(notes, "domain-notifications.json"), "file", PANEL_USER,
              NOTIFY_GROUP, 0o640, True, True),
        Entry("notifications_lock", join(notes, "notifications.lock"), "file", PANEL_USER,
              NOTIFY_GROUP, 0o600, False, True),
        Entry("notifications_journal", join(notes, "notifications-audit.jsonl"), "file",
              PANEL_USER, NOTIFY_GROUP, 0o640, False, True),
        # Written by the panel, read by the local probe's dispatcher (the
        # only member of the read group). New files get 0644 from the
        # writer, existing ones keep their mode; the setgid bit gives them
        # the group. Optional: provisioning creates it with --with-panel.
        Entry("domains_dir", domains, "dir", PANEL_USER, DOMAIN_READ_GROUP, 0o2750, True, True),
        Entry("domains_file", join(domains, "domains.json"), "file", PANEL_USER,
              DOMAIN_READ_GROUP, 0o644, False, True),
    )
    acl_paths = []
    for path, optional in ([(p, False) for p in _ancestors(etc) + _ancestors(var_lib)]
                           + [(master_conf, False), (master_state, True)]
                           + [(e.path, e.optional) for e in entries]):
        if path not in [p for p, _ in acl_paths]:
            acl_paths.append((path, optional))
    return Layout(join(master_conf, "alerting.conf"), join(master_state, "alerts"),
                  join(master_state, "alerts", "channel-status.json"), tuple(acl_paths), entries,
                  join(domains, "domains.json"), setup)


PRODUCTION = layout()


def _errno_name(number):
    return errno.errorcode.get(number, "E?")


# ----------------------------------------------------------------------
# 1. Identity
# ----------------------------------------------------------------------

def capabilities(status_file=STATUS_FILE):
    """None when CapEff, CapPrm and CapAmb are all zero, else a failure."""
    try:
        with open(status_file, encoding="ascii") as handle:
            text = handle.read(65536)
    except (OSError, ValueError):
        return ("capabilities_unresolved", "status")
    found = {}
    for line in text.splitlines():
        key, _, value = line.partition(":")
        if key in CAPABILITY_KEYS:
            found[key] = value.strip()
    try:
        values = [int(found[key], 16) for key in CAPABILITY_KEYS]
    except (KeyError, ValueError):
        return ("capabilities_unresolved", "status")
    if any(values):
        return ("capabilities_present", "effective/permitted/ambient")
    return None


def identity(status_file=STATUS_FILE):
    uids, gids = os.getresuid(), os.getresgid()
    if 0 in uids:
        return ("root_identity", "uid 0")
    try:
        account = pwd.getpwuid(uids[1])
    except (KeyError, OSError):
        return ("identity_unresolved", "account lookup")
    if account.pw_name != PANEL_USER or set(uids) != {account.pw_uid}:
        return ("wrong_account", "not " + PANEL_USER)
    try:
        master = grp.getgrnam(MASTER_GROUP)
        groups = set(gids) | set(os.getgroups()) | {account.pw_gid}
    except (KeyError, OSError):
        return ("identity_unresolved", MASTER_GROUP + " lookup")
    if master.gr_gid in groups or PANEL_USER in master.gr_mem:
        return ("master_group_member", MASTER_GROUP)
    return capabilities(status_file)


# ----------------------------------------------------------------------
# 2-3. Open probes: never read, never block
# ----------------------------------------------------------------------

def probe(path):
    """None when `path` opened (closed at once, nothing read), else the
    errno of the refusal."""
    try:
        fd = os.open(path, PROBE_FLAGS)
    except OSError as error:
        return error.errno or -1
    os.close(fd)
    return None


def check_token(path):
    result = probe(path)
    if result == errno.EACCES:
        return None
    if result is None:
        return ("token_readable", path)
    if result == errno.ENOENT:
        return ("token_missing", path)
    return ("token_check_failed", _errno_name(result))


def check_secondary(name, path):
    result = probe(path)
    if result in (errno.EACCES, errno.ENOENT):
        return None
    if result is None:
        return (name + "_accessible", path)
    return (name + "_check_failed", _errno_name(result))


# ----------------------------------------------------------------------
# 4. Provisioned layout
# ----------------------------------------------------------------------

def _ids():
    """(users, groups) by name, or None when a required one is missing. The
    domain read group is optional here: it is required only when an entry
    owned by it exists (check_layout)."""
    try:
        users = {PANEL_USER: pwd.getpwnam(PANEL_USER).pw_uid, "root": 0}
        groups = {name: grp.getgrnam(name).gr_gid for name in (PANEL_GROUP, NOTIFY_GROUP)}
    except KeyError:
        return None
    try:
        groups[DOMAIN_READ_GROUP] = grp.getgrnam(DOMAIN_READ_GROUP).gr_gid
    except KeyError:
        pass
    return users, groups


def check_layout(entries):
    ids = _ids()
    if ids is None:
        return ("identity_unresolved", "layout account or group lookup")
    users, groups = ids
    for entry in entries:
        try:
            info = os.lstat(entry.path)
        except FileNotFoundError:
            if entry.optional:
                continue
            return ("layout_missing", entry.name)
        except OSError as error:
            return ("layout_inconclusive", f"{entry.name} {_errno_name(error.errno)}")
        if entry.owner not in users or entry.group not in groups:
            return ("identity_unresolved", f"{entry.name} owner or group lookup")
        kind = stat.S_ISDIR if entry.kind == "dir" else stat.S_ISREG
        mode = stat.S_IMODE(info.st_mode)
        if (not kind(info.st_mode)
                or (entry.kind == "file" and info.st_nlink != 1)
                or info.st_uid != users[entry.owner]
                or info.st_gid != groups[entry.group]
                or (mode != entry.mode if entry.exact else mode & ~entry.mode)):
            return ("layout_invalid", entry.name)
    return None


# ----------------------------------------------------------------------
# 5. ACLs
# ----------------------------------------------------------------------

def acl_tags(value):
    """The tags of a posix_acl xattr value, or None when malformed."""
    if len(value) < 4 or (len(value) - 4) % 8:
        return None
    if struct.unpack_from("<I", value)[0] != ACL_VERSION:
        return None
    return {struct.unpack_from("<H", value, offset)[0] for offset in range(4, len(value), 8)}


def check_acl(path, optional=False):
    for name in (ACL_ACCESS, ACL_DEFAULT):
        try:
            value = os.getxattr(path, name)
        except AttributeError:
            return ("acl_unsupported", path)
        except OSError as error:
            if error.errno == errno.ENODATA:
                continue
            if error.errno == errno.ENOENT and optional:
                return None
            if error.errno in UNSUPPORTED:
                return ("acl_unsupported", path)
            return ("acl_inconclusive", f"{path} {_errno_name(error.errno)}")
        tags = acl_tags(value)
        if tags is None:
            return ("acl_inconclusive", f"{path} malformed")
        if name == ACL_DEFAULT:
            return ("acl_default", path)
        if tags - ACL_BASE_TAGS:
            return ("acl_extended", path)
    return None


# ----------------------------------------------------------------------
# The check
# ----------------------------------------------------------------------

def check(where=PRODUCTION, status_file=STATUS_FILE):
    """None when isolated, else (code, detail). Stops at the first failure."""
    failure = identity(status_file) or check_token(where.token)
    failure = (failure or check_secondary("alerts", where.alerts)
               or check_secondary("status", where.status))
    failure = failure or check_layout(where.entries)
    for path, optional in where.acl_paths:
        failure = failure or check_acl(path, optional)
    return failure


def check_config(config, where=PRODUCTION):
    """None when panel.json names exactly this layout's domain configuration
    and state directory, else ("config_mismatch", key). Saving cannot be
    turned off this way: both keys are required."""
    for key, expected in (("domain_config", where.domain_config),
                          ("domain_state_dir", where.domain_state)):
        if config.get(key) != expected:
            return ("config_mismatch", key)
    return None


def enforce_config(config):
    """check_config() for the production layout. Exits 2 on a mismatch."""
    failure = check_config(config)
    if failure is not None:
        print(f"panel: {describe(failure)}", file=sys.stderr, flush=True)
        raise SystemExit(EXIT_CODE)


def describe(failure):
    return "isolation check passed" if failure is None else \
        f"isolation check failed: {failure[0]} ({failure[1]})"


def enforce():
    """The production startup check. Exits 2 on any failure."""
    failure = check()
    print(f"panel: {describe(failure)}", file=sys.stderr, flush=True)
    if failure is not None:
        raise SystemExit(EXIT_CODE)


def main():
    failure = check()
    print(describe(failure))
    return 0 if failure is None else EXIT_CODE


if __name__ == "__main__":
    sys.exit(main())
