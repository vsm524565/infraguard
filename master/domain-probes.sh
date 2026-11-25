#!/usr/bin/env bash

# InfraGuard Master
# Domain probe registry: which probes may submit domain observations.
#
# Run by the Master administrator (as root or the Master service user):
#
#   domain-probes.sh add ID --public-key FILE --domain NAME [--domain NAME]... [--label LABEL]
#   domain-probes.sh list
#   domain-probes.sh remove ID
#
# The public key comes from the probe host (domain-submit.py init-key).
# The Master derives a submission's probe identity from the key that
# verifies its signature, never from fields inside the document, and
# accepts only the domains listed here for that probe.
#
# Records: ${INFRAGUARD_MASTER_STATE_DIR:-/var/lib/infraguard-master}/domain/probes/ID.json
# Exit status: 0 done, 2 usage error, 1 could not write.

set -uo pipefail
export LC_ALL=C
umask 027

ROOT="${INFRAGUARD_MASTER_STATE_DIR:-/var/lib/infraguard-master}/domain"
PROBES="$ROOT/probes"
readonly ID_RE='^[a-z0-9][a-z0-9-]{0,31}$'
readonly DOMAIN_RE='^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.com$'

die() {
    printf 'domain-probes: %s\n' "$2" >&2
    exit "$1"
}

lock() {
    mkdir -p -- "$PROBES" 2>/dev/null || die 1 "cannot create $PROBES"
    exec 9>>"$ROOT/lock" || die 1 "cannot open $ROOT/lock"
    flock -w 10 9 || die 1 "domain state is locked by another writer"
}

cmd_add() {
    local id="${1:-}" key_file="" label="" pem
    local -a domains=()
    shift || true
    [[ "$id" =~ $ID_RE ]] || die 2 "probe ID must be 1-32 lowercase letters, digits or dashes"
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --public-key) [[ $# -ge 2 ]] || die 2 "--public-key needs a file"; key_file="$2"; shift 2 ;;
            --domain) [[ $# -ge 2 ]] || die 2 "--domain needs a name"; domains+=("${2,,}"); shift 2 ;;
            --label) [[ $# -ge 2 ]] || die 2 "--label needs a value"; label="$2"; shift 2 ;;
            *) die 2 "unknown option: $1" ;;
        esac
    done
    [[ -n "$key_file" && -r "$key_file" ]] || die 2 "--public-key must name a readable file"
    ((${#domains[@]} > 0)) || die 2 "at least one --domain is required"
    local domain
    for domain in "${domains[@]}"; do
        [[ "$domain" =~ $DOMAIN_RE ]] || die 2 "not a lowercase .com domain: $domain"
    done
    [[ -z "$label" || "$label" =~ ^[A-Za-z0-9._-]{1,64}$ ]] || die 2 "--label: 1-64 letters, digits, dot, dash or underscore"

    # Accept only an Ed25519 public key; store it in openssl's own PEM form.
    openssl pkey -pubin -in "$key_file" -noout -text 2>/dev/null | grep -q '^ED25519 Public-Key' ||
        die 2 "$key_file is not an Ed25519 public key"
    pem="$(openssl pkey -pubin -in "$key_file" 2>/dev/null)" || die 2 "cannot read $key_file"

    lock
    local file="$PROBES/$id.json" temp
    temp="$(mktemp "$PROBES/.$id.XXXXXX")" || die 1 "cannot write in $PROBES"
    if ! printf '%s\n' "${domains[@]}" | jq -R . | jq -s --arg id "$id" --arg label "${label:-$id}" \
            --arg key "$pem" --arg now "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" '
            {probe_id: $id, label: $label, enabled: true, public_key: ($key + "\n"),
             domains: unique, registered_at: $now}' >"$temp" ||
        ! mv -f -- "$temp" "$file"; then
        rm -f -- "$temp"
        die 1 "cannot write $file"
    fi
    printf 'Probe %s registered for %s\n' "$id" "${domains[*]}"
}

cmd_list() {
    [[ -d "$PROBES" ]] || { echo '{"probes": []}'; return 0; }
    local -a files=()
    mapfile -t files < <(find "$PROBES" -maxdepth 1 -name '*.json' | sort)
    if ((${#files[@]} == 0)); then echo '{"probes": []}'; return 0; fi
    jq -s '{probes: map({probe_id, label, enabled, domains, registered_at})}' "${files[@]}"
}

cmd_remove() {
    local id="${1:-}"
    [[ "$id" =~ $ID_RE ]] || die 2 "probe ID must be 1-32 lowercase letters, digits or dashes"
    lock
    [[ -e "$PROBES/$id.json" ]] || die 2 "no probe $id"
    rm -f -- "$PROBES/$id.json" || die 1 "cannot remove $id"
    printf 'Probe %s removed; its submissions are refused from now on\n' "$id"
}

for tool in jq openssl flock; do
    command -v "$tool" >/dev/null 2>&1 || die 1 "required tool not found: $tool"
done

case "${1:-}" in
    add) shift; cmd_add "$@" ;;
    list) shift; [[ $# -eq 0 ]] || die 2 "list takes no options"; cmd_list ;;
    remove) shift; [[ $# -eq 1 ]] || die 2 "remove needs one probe ID"; cmd_remove "$1" ;;
    *) die 2 "usage: domain-probes.sh add|list|remove (see the header of this script)" ;;
esac
