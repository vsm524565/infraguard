#!/usr/bin/env bash

# InfraGuard
# Domain monitoring dispatcher
#
# The local scheduler runs one fixed command every minute (crontab
# installation is part of the integration stage):
#
#     domain-dispatch.sh run
#
# Each run reads the domain configuration, claims the slots that are due
# for each domain and check, runs domain-probe.sh once per domain and
# slot, keeps each document in the bounded spool, and sends the spool
# through the submitter when one is configured.
#
# Commands
#   run        Run due checks, then send the spool.
#   flush      Send the spool only.
#   status     Print each check's schedule, last slot and next run (JSON).
#   validate   Check the configuration; exit 2 with the problems.
#   next       Preview the next runs of a schedule (JSON).
#
# Files
#   ${INFRAGUARD_CONFIG_DIR:-/etc/infraguard}/domains.json   configuration
#   ${INFRAGUARD_STATE_DIR:-/var/lib/infraguard}/domain/     state:
#       dispatch.lock   held for the whole run, so runs never overlap
#       claims/DOMAIN   last claimed slot per check ("check epoch" lines)
#                       and "@through epoch", the last minute evaluated
#       spool/          documents waiting for delivery (spool.sh)
#
# Environment
#   INFRAGUARD_DOMAIN_SUBMITTER   executable that delivers one document
#                                 from standard input (spool.sh lists its
#                                 exit codes). Unset: documents stay in
#                                 the spool, within its limits.
#   INFRAGUARD_DOMAIN_PROBE       probe to run (default domain-probe.sh
#                                 next to this script).
#
# Exit status: 0 done, 2 usage or configuration error, 1 internal error.

set -uo pipefail
export LC_ALL=C
umask 077

DISPATCH_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$DISPATCH_DIR/schedule.sh"
STATE_ROOT="${INFRAGUARD_STATE_DIR:-/var/lib/infraguard}/domain"
SPOOL_DIR="$STATE_ROOT/spool"
source "$DISPATCH_DIR/spool.sh"

CONFIG_FILE="${INFRAGUARD_CONFIG_DIR:-/etc/infraguard}/domains.json"
PROBE="${INFRAGUARD_DOMAIN_PROBE:-$DISPATCH_DIR/domain-probe.sh}"
SUBMITTER="${INFRAGUARD_DOMAIN_SUBMITTER:-}"

readonly CHECK_ORDER=(dns https tls http mail_dns registration)
declare -rA DEFAULT_SCHEDULE=(
    [dns]="* * * * *"
    [https]="* * * * *"
    [tls]="0 * * * *"
    [http]="15 * * * *"
    [mail_dns]="30 * * * *"
    [registration]="0 9 * * *"
)
# A slot is still run up to 10 minutes late (a delayed cron start, or the
# previous run still busy). Older slots are not run: the Master's
# freshness rules show the gap instead of a backfilled result.
readonly GRACE_MINUTES=10
readonly PROBE_TIMEOUT=240
readonly PREVIEW_DAYS=100
readonly MAX_PREVIEW_COUNT=20
readonly MAX_CONFIG_BYTES=262144
readonly MAX_DOMAINS=20

LOG_RANK=30   # WARN; -v gives INFO
NOW=""

log() {
    local level="$1" rank=20
    shift
    case "$level" in WARN) rank=30 ;; ERROR) rank=40 ;; esac
    ((rank >= LOG_RANK)) || return 0
    printf '%s %s domain-dispatch: %s\n' "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" "$level" "$*" >&2
}

die_usage() {
    printf 'domain-dispatch: %s\n' "$1" >&2
    printf 'Usage: domain-dispatch.sh run|flush|status|validate|next [options]\n' >&2
    exit 2
}

utc() {
    date -u -d "@$1" '+%Y-%m-%dT%H:%M:%SZ'
}

# parse_time VALUE: epoch seconds of YYYY-MM-DDTHH:MM[:SS]Z.
parse_time() {
    local value="$1" epoch
    [[ "$value" =~ ^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(:[0-9]{2})?Z$ ]] || return 1
    epoch="$(date -u -d "$value" '+%s' 2>/dev/null)" || return 1
    [[ "$(date -u -d "@$epoch" '+%Y-%m-%dT%H:%M')" == "${value:0:16}" ]] || return 1
    printf '%s' "$epoch"
}

current_time() {
    if [[ -n "$NOW" ]]; then printf '%s' "$NOW"; else date -u '+%s'; fi
}

# ------------------------------------------------------------ configuration

CONFIG_JSON=""
CONFIG_PROBLEMS=()
TIMEZONE="UTC"
DOMAINS=()
# One row per domain and check, in CHECK_ORDER: index -> value.
ROW_DOMAIN=()
ROW_CHECK=()
ROW_ENABLED=()
ROW_SCHEDULE=()

# Structure and value rules, checked by jq. Cron expressions and the
# timezone are checked afterwards in Bash with the same code dispatch uses.
readonly CONFIG_RULES='
def unknown($allowed; $path): (keys - $allowed)[] | "\($path).\(.): unknown field";
def bool_field($o; $k; $path):
  if ($o | has($k)) and ($o[$k] | type) != "boolean" then "\($path).\($k): must be true or false" else empty end;
if type != "object" then "configuration: not a JSON object" else
  unknown(["schema", "schema_version", "revision", "timezone", "probe_label", "domains"]; "configuration"),
  (if .schema != "infraguard.domain-config" then "schema: must be infraguard.domain-config" else empty end),
  (if .schema_version != 1 then "schema_version: only 1 is supported" else empty end),
  (if has("revision") and ((.revision | type) != "number" or .revision != (.revision | floor)
       or .revision < 1 or .revision > 999999999)
   then "revision: must be a whole number from 1 to 999999999" else empty end),
  (if has("timezone") and (.timezone | type) != "string" then "timezone: must be a string" else empty end),
  (if has("probe_label") and ((.probe_label | type) != "string"
       or (.probe_label | test("^[A-Za-z0-9._-]{1,64}$") | not))
   then "probe_label: 1-64 letters, digits, dot, dash or underscore" else empty end),
  (if (.domains | type) != "array" or (.domains | length) == 0 then "domains: must be a non-empty list"
   elif (.domains | length) > $max_domains then "domains: at most \($max_domains)"
   else
     (.domains | to_entries[] | .key as $i | .value as $d | "domains[\($i)]" as $p |
      if ($d | type) != "object" then "\($p): not an object" else
        ($d | unknown(["domain", "include_www", "marker", "require_http_redirect",
                       "require_www_redirect", "dkim_selectors", "checks"]; $p)),
        (if ($d.domain | type) != "string"
             or ($d.domain | test("^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\\.com$") | not)
         then "\($p).domain: must be a lowercase registered .com name" else empty end),
        bool_field($d; "include_www"; $p),
        bool_field($d; "require_http_redirect"; $p),
        bool_field($d; "require_www_redirect"; $p),
        (if ($d | has("marker")) and (($d.marker | type) != "string" or ($d.marker | length) == 0
             or ($d.marker | length) > 1024 or ($d.marker | contains("\n")))
         then "\($p).marker: one line of 1-1024 characters" else empty end),
        (if ($d | has("dkim_selectors")) and (($d.dkim_selectors | type) != "array"
             or ($d.dkim_selectors | length) > 16
             or any($d.dkim_selectors[]; type != "string" or (test("^[A-Za-z0-9_.-]{1,63}$") | not)))
         then "\($p).dkim_selectors: at most 16 DNS labels" else empty end),
        (if ($d | has("checks")) | not then empty
         elif ($d.checks | type) != "object" then "\($p).checks: not an object"
         else
           ($d.checks | unknown($checks; "\($p).checks")),
           ($d.checks | to_entries[] | select(.key | IN($checks[])) | .key as $c | .value as $v
            | "\($p).checks.\($c)" as $cp
            | if ($v | type) != "object" then "\($cp): not an object" else
                ($v | unknown(["enabled", "schedule"]; $cp)),
                bool_field($v; "enabled"; $cp),
                (if ($v | has("schedule")) and ($v.schedule | type) != "string"
                 then "\($cp).schedule: must be a string" else empty end),
                (if $c == "https" and $v.enabled == false
                 then "\($cp).enabled: primary HTTPS cannot be disabled" else empty end)
              end)
         end)
      end),
     ([.domains[] | objects | .domain | strings] | group_by(.) | map(select(length > 1))[]
      | "domains: \(.[0]) is listed more than once")
   end)
end'

# One TSV row per domain and check with defaults applied.
readonly CONFIG_ROWS='
.domains[] as $d | $checks[] as $c
| ((($d.checks // {})[$c]) // {}) as $v
| [$d.domain, $c,
   (if $v | has("enabled") then $v.enabled else true end | tostring),
   ($v.schedule // $defaults[$c])] | @tsv'

load_config() {
    local size problems rows domain check enabled schedule i
    CONFIG_PROBLEMS=()
    if [[ ! -r "$CONFIG_FILE" ]]; then
        CONFIG_PROBLEMS=("cannot read $CONFIG_FILE")
        return 1
    fi
    size="$(stat -c '%s' -- "$CONFIG_FILE" 2>/dev/null)" || size=0
    if ((size > MAX_CONFIG_BYTES)); then
        CONFIG_PROBLEMS=("$CONFIG_FILE is larger than $MAX_CONFIG_BYTES bytes")
        return 1
    fi
    if ! CONFIG_JSON="$(jq -c . "$CONFIG_FILE" 2>/dev/null)"; then
        CONFIG_PROBLEMS=("$CONFIG_FILE is not valid JSON")
        return 1
    fi

    local checks_json defaults_json
    checks_json="$(printf '%s\n' "${CHECK_ORDER[@]}" | jq -R . | jq -cs .)"
    defaults_json="$(for c in "${CHECK_ORDER[@]}"; do printf '%s\t%s\n' "$c" "${DEFAULT_SCHEDULE[$c]}"; done |
        jq -R 'split("\t") | {(.[0]): .[1]}' | jq -cs add)"

    mapfile -t CONFIG_PROBLEMS < <(jq -r --argjson checks "$checks_json" \
        --argjson max_domains "$MAX_DOMAINS" "$CONFIG_RULES" <<<"$CONFIG_JSON")
    ((${#CONFIG_PROBLEMS[@]} == 0)) || return 1

    TIMEZONE="$(jq -r '.timezone // "UTC"' <<<"$CONFIG_JSON")"
    valid_timezone "$TIMEZONE" || CONFIG_PROBLEMS+=("timezone: unknown zone '$TIMEZONE'")

    ROW_DOMAIN=(); ROW_CHECK=(); ROW_ENABLED=(); ROW_SCHEDULE=(); DOMAINS=()
    i=0
    while IFS=$'\t' read -r domain check enabled schedule; do
        if ! cron_compile "$schedule"; then
            CONFIG_PROBLEMS+=("$domain $check schedule '$schedule': $CRON_ERROR")
        fi
        ROW_DOMAIN[i]="$domain"; ROW_CHECK[i]="$check"
        ROW_ENABLED[i]="$enabled"; ROW_SCHEDULE[i]="$schedule"
        [[ " ${DOMAINS[*]} " == *" $domain "* ]] || DOMAINS+=("$domain")
        i=$((i + 1))
    done < <(jq -r --argjson checks "$checks_json" --argjson defaults "$defaults_json" \
        "$CONFIG_ROWS" <<<"$CONFIG_JSON")
    ((${#CONFIG_PROBLEMS[@]} == 0))
}

# probe_arguments DOMAIN SLOT CHECKS: PROBE_ARGS for one probe run.
probe_arguments() {
    local domain="$1" slot="$2" checks="$3" flags marker label revision selector
    local include_www http_redirect www_redirect
    local -a selectors=()
    PROBE_ARGS=(--domain "$domain" --slot "$(utc "$slot")" --checks "$checks")
    flags="$(jq -r --arg d "$domain" '.domains[] | select(.domain == $d)
        | [(if has("include_www") then .include_www else true end),
           (.require_http_redirect // false), (.require_www_redirect // false)]
        | map(tostring) | join(" ")' <<<"$CONFIG_JSON")"
    read -r include_www http_redirect www_redirect <<<"$flags"
    [[ "$include_www" == false ]] && PROBE_ARGS+=(--no-www)
    [[ "$http_redirect" == true ]] && PROBE_ARGS+=(--require-http-redirect)
    [[ "$www_redirect" == true ]] && PROBE_ARGS+=(--require-www-redirect)
    marker="$(jq -j --arg d "$domain" '.domains[] | select(.domain == $d) | .marker // ""' <<<"$CONFIG_JSON")"
    [[ -n "$marker" ]] && PROBE_ARGS+=(--marker "$marker")
    mapfile -t selectors < <(jq -r --arg d "$domain" \
        '.domains[] | select(.domain == $d) | (.dkim_selectors // [])[]' <<<"$CONFIG_JSON")
    for selector in "${selectors[@]}"; do PROBE_ARGS+=(--dkim-selector "$selector"); done
    label="$(jq -r '.probe_label // "local"' <<<"$CONFIG_JSON")"
    PROBE_ARGS+=(--probe-label "$label")
    revision="$(jq -r '.revision // ""' <<<"$CONFIG_JSON")"
    [[ -n "$revision" ]] && PROBE_ARGS+=(--config-revision "$revision")
}

# ------------------------------------------------------------------- state

declare -A CLAIM=()

load_claims() {
    local domain="$1" check epoch
    CLAIM=()
    [[ -r "$STATE_ROOT/claims/$domain" ]] || return 0
    while read -r check epoch; do
        [[ " ${CHECK_ORDER[*]} @through " == *" $check "* && "$epoch" =~ ^[0-9]{10}$ ]] &&
            CLAIM[$check]="$epoch"
    done <"$STATE_ROOT/claims/$domain"
}

save_claims() {
    local domain="$1" check content="" file="$STATE_ROOT/claims/$domain"
    for check in "${CHECK_ORDER[@]}" @through; do
        [[ -n "${CLAIM[$check]:-}" ]] && content+="$check ${CLAIM[$check]}"$'\n'
    done
    { printf '%s' "$content" >"$file.tmp" && mv -f -- "$file.tmp" "$file"; } 2>/dev/null
}

prepare_state() {
    mkdir -p -- "$STATE_ROOT/claims" "$SPOOL_DIR" 2>/dev/null &&
        [[ -w "$STATE_ROOT/claims" && -w "$SPOOL_DIR" ]]
}

# Every child inherits fd 9, and an orphan of a killed probe (an openssl
# or curl still running) would keep the lock and make every later run
# skip. The probe and the submitter are started with fd 9 closed, and the
# lock is released explicitly on exit, which also frees it from any
# process substitution that is still finishing.
acquire_lock() {
    exec 9>"$STATE_ROOT/dispatch.lock" || return 1
    flock -n 9 || return 1
    trap 'flock -u 9 2>/dev/null' EXIT
}

# ---------------------------------------------------------------- commands

# dispatch_domain DOMAIN NOW_MINUTE: claim due slots and run the probe.
dispatch_domain() {
    local domain="$1" now_min="$2" i check first last count slot gap missed through next_time
    local -a slot_checks=()
    local -A due=() NEXT=()
    load_claims "$domain"
    # Each minute is evaluated once. A minute at or before the last one
    # evaluated (a second run, or the clock moving back) runs nothing.
    through="${CLAIM[@through]:-0}"
    ((through < now_min)) || return 0
    CLAIM[@through]="$now_min"

    for i in "${!ROW_DOMAIN[@]}"; do
        [[ "${ROW_DOMAIN[i]}" == "$domain" && "${ROW_ENABLED[i]}" == true ]] || continue
        check="${ROW_CHECK[i]}"
        cron_compile "${ROW_SCHEDULE[i]}" || continue
        first=$((now_min - GRACE_MINUTES * 60))
        ((through + 60 > first)) && first=$((through + 60))
        last="${CLAIM[$check]:-}"
        gap=0
        if [[ -n "$last" ]]; then
            if ((last + 60 < first)); then
                gap=1
            else
                first=$((last + 60))
            fi
        fi
        cron_scan "$TIMEZONE" "$first" "$now_min" 1000
        count=${#CRON_MATCHES[@]}
        ((count > 0)) || continue
        slot="${CRON_MATCHES[count - 1]}"
        missed=$((count - 1))
        # Without an earlier claim the check is new: older slots in the
        # window predate monitoring and are not reported as missed.
        [[ -z "$last" ]] && missed=0
        if ((gap)); then
            # Reported once, when the first slot after the gap is claimed.
            cron_scan "$TIMEZONE" $((last + 60)) $((first - 60)) 1000
            missed=$((missed + ${#CRON_MATCHES[@]}))
        fi
        ((missed > 0)) &&
            log WARN "$domain $check: $missed scheduled slot(s) since $(utc "$last") were not run; running only the newest, $(utc "$slot") (a slot runs at most $GRACE_MINUTES min late)"
        due[$slot]+="${due[$slot]:+,}$check"
        CLAIM[$check]="$slot"
        # The next three slots after this one, for the Master's staleness rule.
        cron_scan "$TIMEZONE" $((slot + 60)) $((slot + PREVIEW_DAYS * 86400)) 3
        NEXT[$slot|$check]=""
        for next_time in "${CRON_MATCHES[@]}"; do
            NEXT[$slot|$check]+="${NEXT[$slot|$check]:+,}$(utc "$next_time")"
        done
    done
    # Claimed before running: a crash mid-run never repeats a slot.
    if ! save_claims "$domain"; then
        log ERROR "$domain: cannot save claims in $STATE_ROOT/claims; not running"
        return 1
    fi
    ((${#due[@]} > 0)) || return 0

    local out="$STATE_ROOT/.probe.out" err="$STATE_ROOT/.probe.err" rc
    for slot in $(printf '%s\n' "${!due[@]}" | sort -n); do
        probe_arguments "$domain" "$slot" "${due[$slot]}"
        IFS=',' read -r -a slot_checks <<<"${due[$slot]}"
        for check in "${slot_checks[@]}"; do
            [[ -n "${NEXT[$slot|$check]}" ]] &&
                PROBE_ARGS+=(--next-slots "$check=${NEXT[$slot|$check]}")
        done
        timeout "$PROBE_TIMEOUT" "$PROBE" "${PROBE_ARGS[@]}" >"$out" 2>"$err" 9>&-
        rc=$?
        if [[ $rc -eq 0 && -s "$out" ]]; then
            if spool_keep "$out" "$domain" "$(current_time)"; then
                log INFO "$domain $(utc "$slot") ${due[$slot]}: kept"
            else
                log ERROR "$domain $(utc "$slot"): cannot write to $SPOOL_DIR"
            fi
        else
            log ERROR "$domain $(utc "$slot") ${due[$slot]}: probe exited $rc: $(head -c 300 "$err" | tr '\n' ' ')"
        fi
    done
    rm -f -- "$out" "$err"
}

flush_spool() {
    local now="$1" rc
    if [[ -z "$SUBMITTER" ]]; then
        spool_trim "$now"
        log INFO "no submitter configured; ${#SPOOL_FILES[@]} document(s) kept"
    elif [[ ! -x "$SUBMITTER" ]]; then
        spool_trim "$now"
        log ERROR "submitter $SUBMITTER is not executable; ${#SPOOL_FILES[@]} document(s) kept"
    else
        spool_flush "$SUBMITTER" "$now"
        rc=$?
        ((SPOOL_DELIVERED > 0)) && log INFO "$SPOOL_DELIVERED document(s) delivered"
        ((SPOOL_REFUSED > 0)) &&
            log WARN "$SPOOL_REFUSED document(s) refused and deleted; last reason: $SPOOL_LAST_REFUSAL"
        if ((rc == 75)); then
            spool_list
            log INFO "delivery unavailable; ${#SPOOL_FILES[@]} document(s) kept for the next run"
        elif ((rc == 78)); then
            spool_list
            log ERROR "submitter configuration: ${SPOOL_LAST_ERROR:-exit 78}; ${#SPOOL_FILES[@]} document(s) kept"
        fi
    fi
    ((SPOOL_DROPPED > 0)) && log WARN "$SPOOL_DROPPED document(s) dropped by spool limits"
    return 0
}

cmd_run() {
    local now now_min status=0 domain problem
    now="$(current_time)"
    now_min=$((now - now % 60))
    spool_limits_valid || { log ERROR "spool limits must be positive whole numbers"; return 2; }
    prepare_state || { log ERROR "cannot create state in $STATE_ROOT"; return 1; }
    if ! acquire_lock; then
        log INFO "previous run still active; this minute is left to the grace window"
        return 0
    fi
    if load_config; then
        for domain in "${DOMAINS[@]}"; do
            dispatch_domain "$domain" "$now_min" || status=1
        done
    else
        for problem in "${CONFIG_PROBLEMS[@]}"; do log ERROR "configuration: $problem"; done
        status=2
    fi
    # Delivery goes on even when the configuration is broken.
    flush_spool "$now"
    return "$status"
}

cmd_flush() {
    local now
    now="$(current_time)"
    spool_limits_valid || { log ERROR "spool limits must be positive whole numbers"; return 2; }
    prepare_state || { log ERROR "cannot create state in $STATE_ROOT"; return 1; }
    acquire_lock || { log INFO "a run is active; it sends the spool itself"; return 0; }
    flush_spool "$now"
}

cmd_validate() {
    local problem
    if ! load_config; then
        for problem in "${CONFIG_PROBLEMS[@]}"; do printf '%s\n' "$problem" >&2; done
        return 2
    fi
    printf 'Configuration is valid: %d domain(s), timezone %s\n' "${#DOMAINS[@]}" "$TIMEZONE"
}

cmd_status() {
    local now i check last next rows="" kept_count kept_bytes=0 oldest="" size problem
    now="$(current_time)"
    if ! load_config; then
        for problem in "${CONFIG_PROBLEMS[@]}"; do printf '%s\n' "$problem" >&2; done
        return 2
    fi
    local current=""
    for i in "${!ROW_DOMAIN[@]}"; do
        [[ "${ROW_DOMAIN[i]}" != "$current" ]] && { current="${ROW_DOMAIN[i]}"; load_claims "$current"; }
        check="${ROW_CHECK[i]}"
        last="${CLAIM[$check]:-}"
        next=""
        if [[ "${ROW_ENABLED[i]}" == true ]] && cron_compile "${ROW_SCHEDULE[i]}"; then
            cron_scan "$TIMEZONE" $((now - now % 60 + 60)) $((now + PREVIEW_DAYS * 86400)) 1
            ((${#CRON_MATCHES[@]})) && next="$(utc "${CRON_MATCHES[0]}")"
        fi
        rows+="$(jq -cn --arg d "$current" --arg c "$check" --arg e "${ROW_ENABLED[i]}" \
            --arg s "${ROW_SCHEDULE[i]}" --arg l "${last:+$(utc "$last")}" --arg n "$next" \
            '{domain: $d, check: $c, enabled: ($e == "true"), schedule: $s,
              last_slot: (if $l == "" then null else $l end),
              next_run: (if $n == "" then null else $n end)}')"$'\n'
    done
    spool_list
    kept_count=${#SPOOL_FILES[@]}
    if ((kept_count > 0)); then
        while read -r size; do kept_bytes=$((kept_bytes + size)); done < <(stat -c '%s' -- "${SPOOL_FILES[@]}")
        oldest="$(utc "$(spool_kept_at "${SPOOL_FILES[0]}")")"
    fi
    printf '%s' "$rows" | jq -s --arg tz "$TIMEZONE" --arg now "$(utc "$now")" \
        --argjson count "$kept_count" --argjson bytes "$kept_bytes" --arg oldest "$oldest" \
        --arg submitter "${SUBMITTER:+configured}" '
        {now: $now, timezone: $tz, checks: .,
         spool: {documents: $count, bytes: $bytes,
                 oldest_kept_at: (if $oldest == "" then null else $oldest end),
                 submitter: (if $submitter == "" then "none" else $submitter end)}}'
}

cmd_next() {
    local schedule="" zone="" count=3 after="" e runs=""
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --schedule) [[ $# -ge 2 ]] || die_usage "--schedule needs a value"; schedule="$2"; shift 2 ;;
            --timezone) [[ $# -ge 2 ]] || die_usage "--timezone needs a value"; zone="$2"; shift 2 ;;
            --count) [[ $# -ge 2 ]] || die_usage "--count needs a value"; count="$2"; shift 2 ;;
            --after) [[ $# -ge 2 ]] || die_usage "--after needs a value"
                after="$(parse_time "$2")" || die_usage "--after must look like 2026-11-25T10:00Z"
                shift 2 ;;
            *) die_usage "unknown option for next: $1" ;;
        esac
    done
    [[ -n "$schedule" ]] || die_usage "next needs --schedule"
    [[ "$count" =~ ^[0-9]{1,2}$ ]] && ((count >= 1 && count <= MAX_PREVIEW_COUNT)) ||
        die_usage "--count must be 1-$MAX_PREVIEW_COUNT"
    if [[ -z "$zone" ]]; then
        zone="UTC"
        load_config 2>/dev/null && zone="$TIMEZONE"
    fi
    valid_timezone "$zone" || die_usage "unknown timezone: $zone"
    cron_compile "$schedule" || die_usage "$CRON_ERROR"
    [[ -n "$after" ]] || after="$(current_time)"
    cron_scan "$zone" $((after - after % 60 + 60)) $((after + PREVIEW_DAYS * 86400)) "$count"
    for e in "${CRON_MATCHES[@]}"; do
        runs+="$(utc "$e")"$'\t'"$(TZ="$zone" date -d "@$e" '+%Y-%m-%d %H:%M %Z')"$'\n'
    done
    printf '%s' "$runs" | jq -R 'split("\t") | {slot: .[0], local: .[1]}' |
        jq -s --arg s "$schedule" --arg z "$zone" --argjson days "$PREVIEW_DAYS" \
            '{schedule: $s, timezone: $z, horizon_days: $days, runs: .}'
}

# -------------------------------------------------------------------- main

[[ $# -ge 1 ]] || die_usage "missing command"
command_name="$1"
shift
rest=()
while [[ $# -gt 0 ]]; do
    case "$1" in
        --config) [[ $# -ge 2 ]] || die_usage "--config needs a value"; CONFIG_FILE="$2"; shift 2 ;;
        --now) [[ $# -ge 2 ]] || die_usage "--now needs a value"
            NOW="$(parse_time "$2")" || die_usage "--now must look like 2026-11-25T10:00Z"
            shift 2 ;;
        -v | --verbose) LOG_RANK=20; shift ;;
        *) rest+=("$1"); shift ;;
    esac
done

for tool in jq date flock timeout stat; do
    command -v "$tool" >/dev/null 2>&1 || { printf 'domain-dispatch: required tool not found: %s\n' "$tool" >&2; exit 1; }
done

case "$command_name" in
    run | flush | status | validate)
        ((${#rest[@]} == 0)) || die_usage "unknown option: ${rest[0]}"
        "cmd_$command_name"
        ;;
    next) cmd_next "${rest[@]}" ;;
    -h | --help) sed -n '3,40p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) die_usage "unknown command: $command_name" ;;
esac
