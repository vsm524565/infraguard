"""Server analysis review (DSSA-informed onboarding, read-only).

The input is an explicit, normalized InfraGuard document that a person
pastes; it is built from a DSSA analysis of the server (DSSA reports no
listener ownership, so owner data is optional and labelled). This module
is pure: no I/O, no lookups, no process, no DSSA code. Output is a review,
never a decision to install.

    {"schema": "infraguard.server-analysis", "schema_version": 1,
     "source": {"kind": "dssa", "label": "dssa-lab-111"},
     "os": {"id": "ubuntu", "version_id": "22.04"},
     "package_manager": "apt-get", "init_system": "systemd",
     "panels": ["aapanel"],
     "web_servers": [{"name": "nginx", "path": "/usr/bin/nginx", "version": "nginx/1.28.3",
                      "service_name": "nginx.service", "service_state": "active",
                      "exec_path": "/www/server/nginx/sbin/nginx"}],
     "listeners": [{"port": 80, "bind": "0.0.0.0",
                    "owner": {"kind": "systemd_unit", "unit": "nginx.service",
                              "exe": "/www/server/nginx/sbin/nginx", "confidence": "inferred"}},
                   {"port": 22, "bind": "0.0.0.0"}]}

Only these fields are accepted (an unknown one is refused by name, never
by value). A listener without owner is "unknown". Owner confidence is what
the SOURCE claims: "confirmed" (it says socket -> pid -> unit was proven by
privileged evidence), "inferred" or "unknown". InfraGuard cannot verify any
of it, so the review reports "reported_confirmed" (only when the claim is
self-consistent), "inferred" or "unknown", always with verified: false.

Supported systems follow the existing Agent installer and onboarding
(onboarding_os.OS_FAMILIES; installer/install.sh detect_package_manager:
apt-get, dnf, yum): an unsupported OS family or package manager, or no
systemd, is a blocker. A release the pilot was not exercised on is only a
note. No same-host matching is done.

    review(document) -> {"valid": bool, "problems": [...], "review": {...} or None}
"""

import re

import onboarding_os

SCHEMA = "infraguard.server-analysis"
SCHEMA_VERSION = 1
MAX_BYTES = 65536
MAX_WEB_SERVERS = 8
MAX_PANELS = 8
MAX_LISTENERS = 200
PACKAGE_MANAGERS = ("apt-get", "dnf", "yum")
# Existing installer behaviour: apt-get on Debian/Ubuntu, dnf/yum on AlmaLinux.
FAMILY_MANAGERS = {"ubuntu": ("apt-get",), "debian": ("apt-get",), "almalinux": ("dnf", "yum")}
# Releases onboarding has been exercised on (onboarding_os legacy values).
EXERCISED = {"ubuntu": ("26.04",), "debian": ("13",), "almalinux": ("10", "10.2")}
WEB_NAMES = ("nginx", "apache", "openlitespeed", "litespeed")
WEB_PORTS = (80, 443)
TIERS = ("confirmed", "inferred", "unknown")
KNOWN_PANELS = ("aapanel", "cyberpanel", "hestia", "cpanel", "directadmin", "plesk", "cloudpanel")

LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}")
ID_RE = re.compile(r"[a-z][a-z0-9-]{0,31}")
VERSION_RE = re.compile(r"[0-9][0-9A-Za-z.+~-]{0,31}")
PATH_RE = re.compile(r"/[A-Za-z0-9._/+@-]{1,200}")
UNIT_RE = re.compile(r"[A-Za-z0-9@._:-]{1,100}\.service")
SERVER_VERSION_RE = re.compile(r"[A-Za-z0-9 ._/+~()-]{1,80}")
BIND_RE = re.compile(r"[0-9A-Za-z.:%*\[\]-]{1,64}")
STATES = ("active", "inactive", "failed", "unknown")
TOP_KEYS = ("schema", "schema_version", "source", "os", "package_manager", "init_system",
            "panels", "web_servers", "listeners")
WEB_KEYS = ("name", "path", "version", "service_name", "service_state", "exec_path")
LISTENER_KEYS = ("port", "bind", "owner")
OWNER_KEYS = ("kind", "unit", "exe", "confidence")


def _unknown(value, allowed, path, problems):
    for key in value:
        if key not in allowed:
            problems.append(f"{path}{str(key)[:40]}: unknown field")


def _text(value, pattern):
    return isinstance(value, str) and value.isascii() and pattern.fullmatch(value) is not None


def _optional(entry, key, pattern, path, problems):
    if key in entry and not _text(entry[key], pattern):
        problems.append(f"{path}{key}: not valid")
        return None
    return entry.get(key)


def parse(document):
    """(clean, problems): the document reduced to allowlisted, checked fields."""
    problems = []
    if not isinstance(document, dict):
        return None, ["document: must be a JSON object"]
    _unknown(document, TOP_KEYS, "", problems)
    if document.get("schema") != SCHEMA or type(document.get("schema_version")) is not int \
            or document.get("schema_version") != SCHEMA_VERSION:
        problems.append(f"schema: must be {SCHEMA} version {SCHEMA_VERSION}")
    clean = {}

    source = document.get("source")
    if not isinstance(source, dict):
        problems.append("source: must be an object")
    else:
        _unknown(source, ("kind", "label"), "source.", problems)
        if source.get("kind") != "dssa":
            problems.append("source.kind: must be dssa")
        if not _text(source.get("label"), LABEL_RE):
            problems.append("source.label: 1-64 letters, digits, space, . _ -")
        clean["label"] = source.get("label") if _text(source.get("label"), LABEL_RE) else None

    system = document.get("os")
    if not isinstance(system, dict):
        problems.append("os: must be an object")
    else:
        _unknown(system, ("id", "version_id"), "os.", problems)
        if not _text(system.get("id"), ID_RE):
            problems.append("os.id: a lowercase identifier such as ubuntu")
        if "version_id" in system and not _text(system["version_id"], VERSION_RE):
            problems.append("os.version_id: not valid")
        clean["os_id"] = system.get("id") if _text(system.get("id"), ID_RE) else None
        clean["version_id"] = system.get("version_id") if _text(system.get("version_id", ""), VERSION_RE) else None

    for key in ("package_manager", "init_system"):
        if not _text(document.get(key), ID_RE):
            problems.append(f"{key}: a lowercase identifier")
        clean[key] = document.get(key) if _text(document.get(key), ID_RE) else None

    panels = document.get("panels", [])
    if not isinstance(panels, list) or len(panels) > MAX_PANELS or not all(_text(p, ID_RE) for p in panels):
        problems.append(f"panels: a list of at most {MAX_PANELS} names")
        panels = []
    clean["panels"] = sorted(set(panels))

    clean["web_servers"], clean["listeners"] = [], []
    web = document.get("web_servers", [])
    if not isinstance(web, list) or len(web) > MAX_WEB_SERVERS:
        problems.append(f"web_servers: a list of at most {MAX_WEB_SERVERS}")
        web = []
    for index, entry in enumerate(web):
        path = f"web_servers[{index}]."
        if not isinstance(entry, dict):
            problems.append(f"web_servers[{index}]: must be an object")
            continue
        _unknown(entry, WEB_KEYS, path, problems)
        if entry.get("name") not in WEB_NAMES:
            problems.append(f"{path}name: one of {', '.join(WEB_NAMES)}")
            continue
        if entry.get("service_state") not in STATES:
            problems.append(f"{path}service_state: one of {', '.join(STATES)}")
            continue
        clean["web_servers"].append({
            "name": entry["name"], "service_state": entry["service_state"],
            "path": _optional(entry, "path", PATH_RE, path, problems),
            "exec_path": _optional(entry, "exec_path", PATH_RE, path, problems),
            "service_name": _optional(entry, "service_name", UNIT_RE, path, problems),
            "version": _optional(entry, "version", SERVER_VERSION_RE, path, problems)})

    listeners = document.get("listeners", [])
    if not isinstance(listeners, list) or len(listeners) > MAX_LISTENERS:
        problems.append(f"listeners: a list of at most {MAX_LISTENERS}")
        listeners = []
    for index, entry in enumerate(listeners):
        path = f"listeners[{index}]."
        if not isinstance(entry, dict):
            problems.append(f"listeners[{index}]: must be an object")
            continue
        _unknown(entry, LISTENER_KEYS, path, problems)
        port = entry.get("port")
        if type(port) is not int or not 1 <= port <= 65535:
            problems.append(f"{path}port: 1-65535")
            continue
        if not _text(entry.get("bind"), BIND_RE):
            problems.append(f"{path}bind: not valid")
            continue
        owner = None
        if "owner" in entry:
            raw = entry["owner"]
            if not isinstance(raw, dict):
                problems.append(f"{path}owner: must be an object")
                continue
            _unknown(raw, OWNER_KEYS, f"{path}owner.", problems)
            if raw.get("kind") not in ("systemd_unit", "process", "unknown") or raw.get("confidence") not in TIERS:
                problems.append(f"{path}owner: kind and confidence are required and checked")
                continue
            owner = {"kind": raw["kind"], "confidence": raw["confidence"],
                     "unit": _optional(raw, "unit", UNIT_RE, f"{path}owner.", problems),
                     "exe": _optional(raw, "exe", PATH_RE, f"{path}owner.", problems)}
        clean["listeners"].append({"port": port, "bind": entry["bind"], "owner": owner})
    return clean, problems


def _blocker(code, message):
    return {"code": code, "message": message}


def _checks(clean):
    """(blockers, warnings, family) for the system part of the analysis."""
    blockers, warnings = [], []
    family = onboarding_os.os_family(clean["os_id"])
    if family is None:
        blockers.append(_blocker("unsupported_os", "This operating system is not supported by the Agent installer "
                                 "(Ubuntu, Debian or AlmaLinux). Use manual Add Server only if you know it works."))
    if clean["package_manager"] not in PACKAGE_MANAGERS:
        blockers.append(_blocker("unsupported_package_manager",
                                 "The Agent installer needs apt-get, dnf or yum."))
    elif family and clean["package_manager"] not in FAMILY_MANAGERS[family]:
        warnings.append(_blocker("package_manager_mismatch",
                                 "The package manager is unusual for this operating system."))
    if clean["init_system"] != "systemd":
        blockers.append(_blocker("systemd_missing", "The Agent runs as a systemd service; systemd was not found."))
    if family and clean["version_id"] and clean["version_id"] not in EXERCISED[family]:
        warnings.append(_blocker("release_not_exercised",
                                 "The installer has no release check, but the pilot was not exercised on this release."))
    return blockers, warnings, family


def _owned_by(listener, server):
    owner = listener["owner"]
    return bool(owner and server["service_name"] and owner["unit"] == server["service_name"])


def _attribute(server, clean):
    """(tier, attribution, ports, notes) for one active web server.

    InfraGuard cannot verify ownership: owner data is only what the source
    reported. The best tier is therefore "reported_confirmed" (the source says
    confirmed AND the report is self-consistent), never a verified one.
      reported_confirmed  a listener on 80/443 names this unit with confidence
                          "confirmed", its executable equals the unit's, no other
                          listener on that port names a different owner and no
                          other web server is active;
      inferred            the unit is active and 80/443 is listening (owner data
                          absent, not confirmed, or demoted below);
      unknown             nothing on 80/443, or 80/443 is attributed elsewhere.
    A claim that contradicts itself is demoted and noted, never trusted."""
    listeners = [li for li in clean["listeners"] if li["port"] in WEB_PORTS]
    notes = []
    mine = [li for li in listeners if _owned_by(li, server)]
    foreign = [li for li in listeners if li["owner"] and li["owner"]["unit"]
               and li["owner"]["unit"] != server["service_name"]]
    if foreign:
        return "unknown", "none", [], ["web_port_other_owner"]
    ports = sorted({li["port"] for li in listeners})
    exe = server["exec_path"]
    mismatched = [li for li in mine if li["owner"]["exe"] and exe and li["owner"]["exe"] != exe]
    if mismatched:
        notes.append("owner_executable_mismatch")
    claims = [li for li in mine if li["owner"]["confidence"] == "confirmed"]
    competing = [li for li in listeners if li["port"] in {c["port"] for c in claims}
                 and li["owner"] and li["owner"]["exe"] and li["owner"]["exe"] != (claims[0]["owner"]["exe"] if claims else None)]
    others_active = [s for s in clean["web_servers"] if s is not server and s["service_state"] == "active"]
    if claims:
        consistent = (not mismatched and exe and all(c["owner"]["exe"] == exe for c in claims)
                      and not competing and not others_active)
        if consistent:
            return "reported_confirmed", "reported_by_source", sorted({c["port"] for c in claims}), notes
        if others_active:
            notes.append("competing_web_server")
        if competing:
            notes.append("competing_listener_owner")
        if not exe or any(not c["owner"]["exe"] for c in claims):
            notes.append("owner_executable_unverifiable")
        notes.append("confirmed_claim_demoted")
    if ports and server["service_state"] == "active":
        return "inferred", "inferred_from_unit_and_port", ports, notes
    return "unknown", "none", [], notes


def _web_server(clean, warnings):
    rank = {"reported_confirmed": 2, "inferred": 1, "unknown": 0}
    active = [s for s in clean["web_servers"] if s["service_state"] == "active"]
    scored = [(rank[_attribute(s, clean)[0]], s) for s in active]
    if not scored:
        warnings.append(_blocker("no_active_web_server", "No active web server was reported."))
        return None
    best = max(score for score, _ in scored)
    top = [s for score, s in scored if score == best]
    if len(active) > 1:
        warnings.append(_blocker("multiple_web_servers", "More than one web server is active."))
    if len(top) != 1:
        warnings.append(_blocker("web_server_ambiguous", "The active web server cannot be told apart."))
        return None
    server = top[0]
    tier, attribution, ports, notes = _attribute(server, clean)
    for code in notes:
        warnings.append(_blocker(code, "A reported ownership claim is inconsistent."))
    warnings.append(_blocker("ownership_unverified",
                             "InfraGuard does not verify which process holds a port; this comes from the pasted analysis."))
    if tier == "unknown" and "web_port_other_owner" not in notes:
        warnings.append(_blocker("web_server_ownership_unknown", "No listener on 80/443 is attributed to this web server."))
    if server["path"] and server["exec_path"] and server["path"] != server["exec_path"] \
            and not server["path"].startswith("/usr/bin/"):
        warnings.append(_blocker("web_server_path_differs", "The service runs a different binary than the one found on PATH."))
    return {"name": server["name"], "version": server["version"], "unit": server["service_name"],
            "exe": server["exec_path"] or server["path"], "service_state": server["service_state"],
            "confidence": tier, "attribution": attribution, "verified": False, "ports": ports}


def _role(listener, server, panels):
    owner = listener["owner"]
    if server and listener["port"] in server["ports"] and (owner is None or _owned_by(listener, {"service_name": server["unit"]})):
        return "web"
    if panels and owner and owner["exe"] and "/panel/" in owner["exe"]:
        return "panel"
    return "other"


def review(document):
    clean, problems = parse(document)
    if problems:
        return {"valid": False, "problems": problems[:30], "review": None}
    blockers, warnings, family = _checks(clean)
    server = _web_server(clean, warnings)
    ports = sorted({li["port"] for li in clean["listeners"] if li["port"] in WEB_PORTS})
    if not ports:
        warnings.append(_blocker("no_web_listener", "Nothing listens on port 80 or 443."))
    rows = []
    for li in sorted(clean["listeners"], key=lambda x: (x["port"], x["bind"])):
        owner = li["owner"]
        rows.append({"port": li["port"], "bind": li["bind"], "role": _role(li, server, clean["panels"]),
                     "owner": (owner["unit"] or owner["exe"]) if owner else None,
                     "confidence": {"confirmed": "reported_confirmed"}.get(owner["confidence"], owner["confidence"]) if owner else "unknown",
                     "verified": False})
    result = {
        "label": clean["label"],
        "os": {"id": clean["os_id"], "version_id": clean["version_id"], "family": family},
        "package_manager": clean["package_manager"], "init_system": clean["init_system"],
        "panels": clean["panels"], "web_server": server, "listeners": rows,
        "blockers": blockers, "warnings": warnings,
        "ready": not blockers,
        "enrollment": {"os": family} if family and not blockers else None,
    }
    return {"valid": True, "problems": [], "review": result}
