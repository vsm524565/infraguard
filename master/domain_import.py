"""Inventory import: preview, select and bulk-add domains (aaPanel pilot).

The source is an explicit, normalized InfraGuard inventory document. It is
supplied by the caller; this module never discovers anything, makes no
network request and runs no probe or dispatcher call while previewing.
DSSA reports carry no site or domain list, so a person or a later reader
produces this document (lab sample: tests/fixtures/aapanel_inventory_111.json).

    {"schema": "infraguard.domain-inventory", "schema_version": 1,
     "source": {"kind": "aapanel", "label": "lab-111"},
     "sites": [{"name": "site.example.com", "aliases": ["www.site.example.com"]}]}

Only these fields are accepted (an unknown one, such as a credential, is
refused by name, never by value). One item is made per apex domain: a
"www." name folds into its apex and sets include_www; the same domain from
several sites is one item.

    preview(inventory, *, config_path)                      -> result, read-only
    bulk_add(inventory, selected, *, config_path, state_dir,
             actor, request_id, now=None)                   -> result

Item checks use the same normalization as the Add domain wizard
(domain_setup.normalize), so only names it accepts can be added; a name it
refuses (for example a .test site or a subdomain) is reported invalid and
never added. Item status: new, already_present, invalid.

bulk_add adds every selected, new, valid domain in ONE transaction on the
same lock, journal and dispatcher check as domain_setup_save, with default
checks and no revision argument (create-if-absent): a repeat or a
concurrent import adds nothing twice. Existing entries, schedules, zone,
notification files and history are not touched; nothing is written when
nothing is new. Result status: saved, unchanged, duplicate (same request
ID repeated), invalid, conflict, busy, unavailable, pending.
"""

import json
import re
import time
from pathlib import Path

import domain_setup
import domain_setup_save as save_mod

SCHEMA = "infraguard.domain-inventory"
SCHEMA_VERSION = 1
OP = "import"
KINDS = ("aapanel",)
MAX_BYTES = 65536
MAX_SITES = 200
MAX_ALIASES = 20
MAX_SELECTED = 100
LABEL_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9 ._-]{0,63}")
HOST_RE = re.compile(r"[a-z0-9.-]{1,253}")
TOP_KEYS = ("schema", "schema_version", "source", "sites")
SOURCE_KEYS = ("kind", "label")
SITE_KEYS = ("name", "aliases")


def _unknown(value, allowed, path, problems):
    for key in value:
        if key not in allowed:
            problems.append(f"{path}{str(key)[:40]}: unknown field")


def parse(inventory):
    """(sites, problems). sites: [[hostname, ...], ...], lower-cased and
    stripped; a name that is not plain host text is None."""
    problems = []
    if not isinstance(inventory, dict):
        return [], ["inventory: must be a JSON object"]
    _unknown(inventory, TOP_KEYS, "", problems)
    if inventory.get("schema") != SCHEMA or inventory.get("schema_version") != SCHEMA_VERSION \
            or type(inventory.get("schema_version")) is not int:
        problems.append(f"schema: must be {SCHEMA} version {SCHEMA_VERSION}")
    source = inventory.get("source")
    if not isinstance(source, dict):
        problems.append("source: must be an object")
    else:
        _unknown(source, SOURCE_KEYS, "source.", problems)
        if source.get("kind") not in KINDS:
            problems.append(f"source.kind: must be one of {', '.join(KINDS)}")
        label = source.get("label")
        if not isinstance(label, str) or not LABEL_RE.fullmatch(label):
            problems.append("source.label: 1-64 letters, digits, space, . _ -")
    raw = inventory.get("sites")
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_SITES:
        problems.append(f"sites: a list of 1 to {MAX_SITES} sites")
        return [], problems
    sites = []
    for index, site in enumerate(raw):
        path = f"sites[{index}]."
        if not isinstance(site, dict):
            problems.append(f"sites[{index}]: must be an object")
            continue
        _unknown(site, SITE_KEYS, path, problems)
        aliases = site.get("aliases", [])
        if not isinstance(aliases, list) or len(aliases) > MAX_ALIASES:
            problems.append(f"{path}aliases: a list of at most {MAX_ALIASES} names")
            continue
        names = [site.get("name"), *aliases]
        sites.append([_host(n) for n in names])
    return sites, problems


def _host(value):
    if not isinstance(value, str) or not value.isascii():
        return None
    host = value.strip().lower().rstrip(".")
    return host if HOST_RE.fullmatch(host) else None


def items(inventory):
    """(items, problems, ignored). ignored counts names that are not plain
    host text (wildcards, spaces, non-ASCII). One item per apex, in first-seen order:
    {"domain", "include_www", "valid", "errors", "draft"}. Not compared with
    the saved configuration (see classify)."""
    sites, problems = parse(inventory)
    found = {}
    invalid = 0
    for hosts in sites:
        for host in hosts:
            if host is None:
                invalid += 1
                continue
            www = host.startswith("www.") and host.count(".") >= 2
            apex = host[4:] if www else host
            entry = found.setdefault(apex, {"domain": apex, "include_www": False})
            entry["include_www"] = entry["include_www"] or www
    out = []
    for entry in found.values():
        _, _, _, errors = domain_setup.normalize({"domain": entry["domain"],
                                                  "include_www": entry["include_www"]})
        messages = [m for step in domain_setup.STEPS for m in errors.by_step[step]]
        out.append({**entry, "valid": not messages, "errors": messages})
    return out, problems, invalid


def _present(config):
    """Set of saved domain names, or None when any entry is not an object
    with a text domain (a hand-edited file): such a file is never merged into."""
    names = set()
    for entry in config["domains"]:
        if not isinstance(entry, dict) or not isinstance(entry.get("domain"), str):
            return None
        names.add(entry["domain"])
    return names


def _saved(config_path):
    """(set of saved domains, revision, config) or raises OSError/ValueError."""
    data = save_mod._read_config(Path(config_path))
    if data is None:
        return set(), 0, None
    config = json.loads(data)
    if not isinstance(config, dict) or not isinstance(config.get("domains"), list) \
            or type(config.get("revision", 0)) is not int:
        raise ValueError("the saved domain configuration cannot be read")
    present = _present(config)
    if present is None:
        raise ValueError("the saved domain configuration cannot be read")
    return present, config.get("revision", 0), config


def _row(item, present):
    status = "invalid" if not item["valid"] else ("already_present" if item["domain"] in present
                                                  else "new")
    return {"domain": item["domain"], "include_www": item["include_www"], "status": status,
            "errors": item["errors"]}


def _refusal(status, code, message, problems=None, **fields):
    return {"status": status, "saved": False, "code": code, "message": message,
            "problems": problems or [], "items": [], "revision": None, "audit": None, **fields}


def preview(inventory, *, config_path):
    """Items and what a bulk add would do. Read-only; no lock, no dispatcher."""
    rows, problems, invalid = items(inventory)
    if problems:
        return _refusal("invalid", "invalid_inventory", "The inventory is not valid.", problems)
    try:
        present, revision, _ = _saved(config_path)
    except (OSError, ValueError, RecursionError):
        return _refusal("unavailable", "config_unreadable",
                        "The saved domain configuration cannot be read.")
    items_ = [_row(r, present) for r in rows]
    counts = {s: sum(1 for i in items_ if i["status"] == s) for s in ("new", "already_present", "invalid")}
    return {"status": "preview", "saved": False, "code": None, "message": None,
            "problems": [], "items": items_, "ignored_hostnames": invalid,
            "counts": counts, "revision": revision, "audit": None}


def bulk_add(inventory, selected, *, config_path, state_dir, actor, request_id, now=None):
    """Add the selected domains that are valid and absent. See the module docstring."""
    actor = save_mod.check_actor(actor)
    config_path, state_dir = Path(config_path), Path(state_dir)
    errors = save_mod._errors()
    save_mod._check_request(request_id, 0, errors)
    if errors.any():
        return _refusal("invalid", "invalid_request", "The request ID is not valid.",
                        errors.by_step["review"])
    if not isinstance(selected, list) or not 1 <= len(selected) <= MAX_SELECTED \
            or not all(isinstance(s, str) and HOST_RE.fullmatch(s) for s in selected):
        return _refusal("invalid", "invalid_selection",
                        f"Select 1 to {MAX_SELECTED} domains from the preview.")
    rows, problems, _ = items(inventory)
    if problems:
        return _refusal("invalid", "invalid_inventory", "The inventory is not valid.", problems)
    by_name = {r["domain"]: r for r in rows}
    order = list(dict.fromkeys(selected))          # a repeated selection counts once
    chosen = [by_name.get(name) for name in order]
    now = time.time() if now is None else now
    return save_mod._transaction(state_dir, config_path, now, order[0][:253], lambda journal, records: _locked(
        journal, records, order, chosen, config_path, actor, request_id, now))


def _locked(journal, records, order, chosen, config_path, actor, request_id, now):
    errors = save_mod._errors()
    # A selection that is not in the inventory is never echoed: its row has no name.
    rows = [{"domain": None, "include_www": None, "status": "invalid",
             "errors": ["not in the inventory"]} if c is None else None
            for c in chosen]
    # Request identity: every selected name in order with its fate from the inventory
    # alone (not from the saved file, which changes), so an added unknown or invalid
    # name is a different request.
    digest = save_mod._sha256(json.dumps(
        [[n, "unknown" if c is None else ("valid" if c["valid"] else "invalid"),
          None if c is None else c["include_www"]] for n, c in zip(order, chosen)],
        separators=(",", ":")).encode())
    earlier = save_mod._previous(records, request_id)
    if earlier:
        same = earlier.get("op") == OP and earlier.get("digest") == digest \
            and earlier.get("actor") == actor
        if same and earlier["event"] == "committed":
            return {"status": "duplicate", "saved": True, "code": None, "message": None,
                    "problems": [], "items": [], "revision": earlier.get("to_revision"),
                    "audit": "recorded"}
        if not same:
            return _refusal("conflict", "request_reused",
                            "This request ID was already used for a different import.")
    try:
        data = save_mod._read_config(config_path)
        config = None if data is None else json.loads(data)
    except (OSError, ValueError, RecursionError):
        config = False
    if config is False or (config is not None and (
            not isinstance(config, dict) or not isinstance(config.get("domains"), list)
            or type(config.get("revision", 0)) is not int)):
        return _refusal("unavailable", "config_unreadable",
                        "The saved domain configuration cannot be read.")
    if config is None:
        config = {"schema": domain_setup.SCHEMA, "schema_version": domain_setup.SCHEMA_VERSION,
                  "timezone": "UTC", "domains": []}
        current = 0
    else:
        current = config.get("revision", 0)
    present = _present(config)
    if present is None:
        return _refusal("unavailable", "config_unreadable",
                        "The saved domain configuration cannot be read.")

    result_rows, additions = [], []
    for name, item, miss in zip(order, chosen, rows):
        if miss:
            result_rows.append(miss)
            continue
        row = _row(item, present)
        if row["status"] == "new":
            row["status"] = "added"
            config_, _, _, _ = domain_setup.normalize({"domain": name,
                                                       "include_www": item["include_www"]})
            additions.append(config_["domains"][0])
        result_rows.append(row)
    if not additions:
        return {"status": "unchanged", "saved": False, "code": None, "message": None,
                "problems": [], "items": result_rows, "revision": current, "audit": None}
    if current >= save_mod.MAX_REVISION:
        return _refusal("unavailable", "revision_exhausted",
                        "The configuration revision cannot be increased.")
    config["domains"].extend(additions)
    config["revision"] = current + 1
    body = (json.dumps(config, indent=2, ensure_ascii=True) + "\n").encode("utf-8")
    if len(body) > save_mod.MAX_CONFIG_BYTES:
        return _refusal("invalid", "config_too_large",
                        f"The configuration would exceed {save_mod.MAX_CONFIG_BYTES} bytes.")
    added = [a["domain"] for a in additions]
    outcome = save_mod._commit(journal, config_path, body, current + 1, actor, request_id,
                               digest, added[0], current, now, errors, op=OP,
                               extra={"domains": added})
    saved = outcome["status"] == "saved"
    return {"status": outcome["status"], "saved": outcome["saved"], "code": outcome["code"],
            "message": outcome["message"], "problems": outcome["errors"]["review"],
            "items": result_rows if saved else [], "revision": outcome["revision"],
            "audit": outcome["audit"]}
