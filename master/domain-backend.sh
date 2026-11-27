#!/usr/bin/env bash

# InfraGuard Master
# Domain monitoring backend: observations, current state and incidents.
#
# Called by master/domain_bridge.py with structured input on standard
# input or as arguments, never with raw HTTP. The bridge has already
# authenticated the probe and validated the document with
# master/domain_contract.py; the checks here only guard the file paths
# and the invariants this script depends on.
#
# Commands
#   apply                stdin {"probe_id", "received_at" (epoch seconds),
#                        "document"}. Prints {"result": "applied" |
#                        "duplicate" | "too_old", ...}.
#   list [--now EPOCH]   Summary of every domain (JSON).
#   show DOMAIN [--now EPOCH]
#                        One domain: checks, expiry, incidents (JSON).
#
# State, under ${INFRAGUARD_MASTER_STATE_DIR:-/var/lib/infraguard-master}/domain:
#   lock                           held exclusively by every write and
#                                  shared by every read (list, show)
#   probes/ID.json                 registered probes (domain-probes.sh)
#   domains/D/current.json         latest result per check, primary
#                                  availability, and the deduplication index
#   domains/D/history/DAY.jsonl    every accepted check result, 7 days
#   domains/D/incidents/open/availability.json
#   domains/D/incidents/open/certificate.json, registration.json
#                                  open expiry incidents
#   domains/D/incidents/history/*.json   recovered incidents, 90 days
#   notifications/pending/*.json   notification work for the existing
#                                  Telegram outbox (handed over in the
#                                  integration stage; nothing is sent here)
#
# Exit status: 0 done (JSON on stdout), 2 invalid input, 3 unknown
# domain, 1 state could not be read or written.

set -uo pipefail
export LC_ALL=C
umask 027

ROOT="${INFRAGUARD_MASTER_STATE_DIR:-/var/lib/infraguard-master}/domain"
readonly MAX_INPUT_BYTES=300000
readonly FAILED_SLOTS_TO_OPEN=3     # consecutive DOWN primary slots
readonly EXPIRY_WARNING_DAYS=30      # expiry incident below this many days left
readonly EXPIRY_CRITICAL_DAYS=7      # ... and CRITICAL below this many (same as the probe)
readonly STALE_GRACE=120            # seconds after the third expected slot
readonly DEDUP_WINDOW=172800        # slots older than 48 h are not accepted
readonly FUTURE_LIMIT=600           # slots more than 10 min ahead are refused
readonly HISTORY_DAYS=7
readonly INCIDENT_HISTORY_DAYS=90
readonly PENDING_MAX=200            # pending notifications kept at most
readonly LOCK_WAIT=10
readonly READ_LOCK_WAIT=5         # below the bridge's 10 s backend timeout

DOMAIN_RE='^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.com$'

fail() {
    printf 'domain-backend: %s\n' "$2" >&2
    exit "$1"
}

# atomic_write FILE: standard input to FILE through a temporary file.
atomic_write() {
    local file="$1" temp
    temp="$(mktemp "${file%/*}/.${file##*/}.XXXXXX")" || return 1
    if cat >"$temp" && mv -f -- "$temp" "$file"; then
        return 0
    fi
    rm -f -- "$temp"
    return 1
}

# ------------------------------------------------------------------- apply

# The state transition for one document, as one pure jq program:
# inputs $cur[0] (current.json or null), $in[0] (the apply input),
# $incident[0] (the open availability incident or null) and $expiry[0]
# ({certificate, registration}: each open expiry incident or null), all read from
# files (--slurpfile) because they can exceed the 128 KiB limit on one
# command-line argument; output is everything to write.
readonly TRANSITION='
def epoch: strptime("%Y-%m-%dT%H:%M:%SZ") | mktime;
def hhmm: strftime("%H:%M UTC");
def primary_status($https; $tls; $ep):
  ([$https[] | select(.endpoint == $ep and .target != null) | .outcome]) as $o
  | if ($o | length) == 0 or all($o[]; . != "PASS") then "DOWN"
    elif any($o[]; . != "PASS")
         or any($tls[]; .endpoint == $ep and .target != null and .outcome == "WARNING")
    then "DEGRADED" else "UP" end;
def primary_reason($https; $ep; $status):
  if $status == "DOWN"
  then ([$https[] | select(.endpoint == $ep and .outcome != "PASS") | .reason] | first)
       // "No primary HTTPS result"
  else ([$https[] | select(.endpoint == $ep and .outcome == "PASS") | .reason] | first)
  end;
def minutes($seconds): ($seconds / 60 | floor) as $m
  | if $m < 60 then "\($m) min" else "\($m / 60 | floor) h \($m % 60) min" end;
def rank: {"WARNING": 1, "CRITICAL": 2}[.] // 0;
def band($days):
  if $days < $expiry_critical then "CRITICAL"
  elif $days < $expiry_warning then "WARNING" else null end;
def left($days):
  if $days <= 0 then "has expired" else "expires in \($days) day\(if $days == 1 then "" else "s" end)" end;

$in[0] as $in | $incident[0] as $incident | $expiry[0] as $expiry_open
| $in.document as $d | $in.probe_id as $p | $in.received_at as $now
| ($d.slot | epoch) as $slot
| ($cur[0] // {domain: $d.domain, checks: {}, primary: null, seen: {}}) as $c
| [$d.checks[] | select($c.seen["\($p)|\(.)|\($slot)"] == null)] as $new
| [$new[] | select(($c.checks[.].slot // -1) <= $slot)] as $fresh
| def rows($check): [$d.observations[] | select(.check == $check)];
  if ($new | length) == 0 then {result: "duplicate", checks: $d.checks}
  else
    (reduce $fresh[] as $check ($c.checks;
       .[$check] = {slot: $slot, received_at: $now, probe_id: $p,
                    probe_label: $d.probe_label, config_revision: $d.config_revision,
                    next_slots: ((($d.next_slots // {})[$check]) | if . == null then null
                                 else map(epoch) end),
                    observations: rows($check)})) as $checks
    | (if ($fresh | index("https")) == null then {primary: $c.primary, incident: null, notes: []}
       else
         rows("https") as $https
         | (if ($d.checks | index("tls")) != null then rows("tls")
            else ($c.checks.tls.observations // []) end) as $tls
         | primary_status($https; $tls; $d.primary_endpoint) as $status
         | primary_reason($https; $d.primary_endpoint; $status) as $reason
         | ($c.primary // {consecutive_failed: 0, failed_slots: [], last_success_slot: null}) as $prev
         # The sum is parenthesised before "as": jq 1.7 and earlier bind
         # "as" to the last term only (here the second object).
         | ((if $status == "DOWN"
             then {consecutive_failed: ($prev.consecutive_failed + 1),
                   failed_slots: (($prev.failed_slots + [{slot: $slot, reason: $reason}]) | .[-3:]),
                   last_success_slot: $prev.last_success_slot}
             else {consecutive_failed: 0, failed_slots: [], last_success_slot: $slot} end)
            + {slot: $slot, status: $status, reason: $reason, received_at: $now,
               probe_label: $d.probe_label}) as $primary
         | (if $status == "DOWN" and $incident == null
               and $primary.consecutive_failed >= $failed_to_open then
              ($primary.failed_slots[0].slot) as $since
              | "\($d.domain):availability:\($since)" as $id
              | {action: "open",
                 record: {incident_id: $id, domain: $d.domain, check: "availability",
                          condition: "active", probe_id: $p, probe_label: $d.probe_label,
                          since_slot: ($since | todate), opened_at: ($now | todate),
                          recovered_slot: null, recovered_at: null,
                          summary: "Primary HTTPS down: \($reason)",
                          evidence: [$primary.failed_slots[] | {slot: (.slot | todate), reason}],
                          timeline: [{event: "opened", slot: ($slot | todate),
                                      recorded_at: ($now | todate),
                                      detail: "\($primary.consecutive_failed) consecutive failed slots"}]},
                 note: {event: "opened", incident_id: $id,
                        text: "[DOMAIN] \($d.domain) is DOWN: primary HTTPS failed \($primary.consecutive_failed) checks in a row from probe \($d.probe_label), since \($since | hhmm). \($reason)"}}
            elif $status == "DOWN" and $incident != null then
              {action: "update",
               record: ($incident | .evidence = [$primary.failed_slots[] | {slot: (.slot | todate), reason}]
                                  | .summary = "Primary HTTPS down: \($reason)")}
            elif $incident != null then
              ($incident.since_slot | epoch) as $since
              | {action: "recover",
                 record: ($incident | .condition = "recovered"
                          | .recovered_slot = ($slot | todate) | .recovered_at = ($now | todate)
                          | .timeline += [{event: "recovered", slot: ($slot | todate),
                                           recorded_at: ($now | todate),
                                           detail: "Primary HTTPS \($status): \($reason)"}]),
                 note: {event: "recovered", incident_id: $incident.incident_id,
                        text: "[DOMAIN] \($d.domain) is UP again at \($slot | hhmm) after \(minutes($slot - $since)) (down since \($since | hhmm)). \($reason)"}}
            else null end) as $change
         | {primary: $primary, incident: $change,
            notes: (if $change.note then [$change.note] else [] end)}
       end) as $avail
    # Expiry incidents: the apex certificate (lowest days left over its
    # addresses) and the registration, from the fresh results of this slot only.
    # A result without days left (a failed handshake or lookup) changes
    # nothing: an expired, unreachable certificate is left to the
    # availability incident.
    | [ {name: "certificate", source: "tls", what: "the TLS certificate of \($d.primary_endpoint)",
         rows: [rows("tls")[] | select(.endpoint == $d.primary_endpoint and .target != null
                                       and (.evidence.days_remaining | type) == "number")]},
        {name: "registration", source: "registration", what: "the domain registration",
         rows: [rows("registration")[] | select((.evidence.days_remaining | type) == "number")]}
      | . as $e
      | select(($fresh | index($e.source)) != null and ($e.rows | length) > 0)
      | ($e.rows | min_by(.evidence.days_remaining)) as $row
      | $row.evidence.days_remaining as $days
      | ($row.evidence.expires_at // "an unknown date") as $until
      | band($days) as $sev
      | $expiry_open[$e.name] as $open
      | "\($e.what | .[:1] | ascii_upcase)\($e.what | .[1:]) \(left($days)) (\($until))" as $summary
      | {slot: ($slot | todate), reason: $row.reason} as $evidence
      | if $sev != null and $open == null then
          "\($d.domain):\($e.name):\($slot)" as $id
          | {name: $e.name, action: "open",
             record: {incident_id: $id, domain: $d.domain, check: $e.name,
                      severity: $sev, peak_severity: $sev, condition: "active",
                      probe_id: $p, probe_label: $d.probe_label,
                      since_slot: ($slot | todate), opened_at: ($now | todate),
                      recovered_slot: null, recovered_at: null,
                      expires_at: $row.evidence.expires_at, days_remaining: $days,
                      summary: $summary, evidence: [$evidence],
                      timeline: [{event: "opened", slot: ($slot | todate), recorded_at: ($now | todate),
                                  detail: "\($sev): \($days) days left"}]},
             note: {event: "opened", incident_id: $id,
                    text: "[DOMAIN] \($sev) \($d.domain): \($e.what) \(left($days)), on \($until). Seen by probe \($d.probe_label)."}}
        elif $sev != null then
          # Parenthesised before "as" for jq 1.7 (see the primary above).
          (($sev | rank) > (($open.peak_severity // $open.severity) | rank)) as $escalated
          | {name: $e.name, action: "update",
             record: ($open
                      | .severity = $sev
                      | .peak_severity = (if $escalated then $sev else (.peak_severity // .severity) end)
                      | .expires_at = $row.evidence.expires_at | .days_remaining = $days
                      | .summary = $summary
                      | .evidence = ((.evidence + [$evidence]) | .[-3:])
                      | if $sev != $open.severity then
                          .timeline += [{event: "severity_changed", slot: ($slot | todate),
                                         recorded_at: ($now | todate),
                                         detail: "\($open.severity) -> \($sev): \($days) days left"}]
                        else . end),
             note: (if $escalated then
                      {event: "escalated", incident_id: $open.incident_id,
                       text: "[DOMAIN] \($sev) \($d.domain): \($e.what) \(left($days)), on \($until) (was \($open.severity))."}
                    else null end)}
        elif $open != null then
          {name: $e.name, action: "recover",
           record: ($open | .condition = "recovered"
                    | .recovered_slot = ($slot | todate) | .recovered_at = ($now | todate)
                    | .expires_at = $row.evidence.expires_at | .days_remaining = $days
                    | .timeline += [{event: "recovered", slot: ($slot | todate),
                                     recorded_at: ($now | todate),
                                     detail: "Renewed: \($days) days left"}]),
           note: {event: "recovered", incident_id: $open.incident_id,
                  text: "[DOMAIN] \($d.domain): \($e.what) was renewed. It now expires on \($until), in \($days) days."}}
        else empty end
      # Unchanged days and severity: nothing to write.
      | select(.action != "update" or .record != $expiry_open[.name])
    ] as $expiry_changes
    | {result: "applied", checks: $new, current_checks: $fresh, late_checks: ($new - $fresh),
       primary_status: (if ($fresh | index("https")) != null then $avail.primary.status else null end),
       incident: $avail.incident,
       expiry_incidents: [$expiry_changes[] | {name, action, record}],
       notifications: [($avail.notes[], ($expiry_changes[] | .note | select(. != null)))
                       | . + {domain: $d.domain, created: $now,
                              label: "domain \(.incident_id) \(.event)"}],
       history: [$new[] as $check | {probe_id: $p, slot: $d.slot, received_at: ($now | todate),
                                     check: $check, late: (($fresh | index($check)) == null),
                                     config_revision: $d.config_revision,
                                     observations: rows($check)}],
       current: ($c + {domain: $d.domain, endpoints: $d.endpoints,
                        primary_endpoint: $d.primary_endpoint, checks: $checks,
                        primary: $avail.primary, last_received_at: $now,
                        seen: ($c.seen + (reduce $new[] as $check ({}; .["\($p)|\($check)|\($slot)"] = $now))
                               | with_entries(select((.key | split("|")[2] | tonumber) >= $now - $window)))})}
  end'

cmd_apply() {
    local input domain slot slot_epoch received dir result incident_file
    input="$(head -c $((MAX_INPUT_BYTES + 1)))"
    ((${#input} <= MAX_INPUT_BYTES)) || fail 2 "input larger than $MAX_INPUT_BYTES bytes"

    jq -e --arg re "$DOMAIN_RE" '
        (.probe_id | type == "string" and test("^[a-z0-9][a-z0-9-]{0,31}$"))
        and (.received_at | type == "number" and . == floor and . > 0)
        and (.document | type == "object")
        and (.document.domain | type == "string" and test($re))
        and (.document.slot | type == "string" and test("^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:00Z$"))
        and (.document.checks | type == "array" and length > 0)
        and (.document.observations | type == "array")' <<<"$input" >/dev/null 2>&1 ||
        fail 2 "input does not have the expected shape"

    domain="$(jq -r '.document.domain' <<<"$input")"
    slot="$(jq -r '.document.slot' <<<"$input")"
    received="$(jq -r '.received_at' <<<"$input")"
    slot_epoch="$(date -u -d "$slot" '+%s' 2>/dev/null)" || fail 2 "slot is not a valid time"
    ((slot_epoch <= received + FUTURE_LIMIT)) || fail 2 "slot is more than 10 minutes in the future"
    if ((slot_epoch < received - DEDUP_WINDOW)); then
        jq -cn --arg d "$domain" --arg s "$slot" '{result: "too_old", domain: $d, slot: $s}'
        return 0
    fi

    dir="$ROOT/domains/$domain"
    # The lock exists and is held before any domain state is created, so
    # a reader never finds published state without its lock (read_lock).
    mkdir -p -- "$ROOT" 2>/dev/null || fail 1 "cannot create $ROOT"
    exec 9>>"$ROOT/lock" || fail 1 "cannot open $ROOT/lock"
    flock -w "$LOCK_WAIT" 9 || fail 1 "domain state is locked by another writer"
    mkdir -p -- "$dir/history" "$dir/incidents/open" "$dir/incidents/history" \
        "$ROOT/notifications/pending" 2>/dev/null || fail 1 "cannot create $dir"

    incident_file="$dir/incidents/open/availability.json"
    WORK="$(mktemp -d "$ROOT/.apply.XXXXXX")" || fail 1 "cannot create a work directory"
    trap 'rm -rf -- "$WORK"' EXIT
    printf '%s' "$input" >"$WORK/input.json"
    if [[ -s "$dir/current.json" ]]; then cp -- "$dir/current.json" "$WORK/current.json"
    else echo null >"$WORK/current.json"; fi
    if [[ -s "$incident_file" ]]; then cp -- "$incident_file" "$WORK/incident.json"
    else echo null >"$WORK/incident.json"; fi
    local name open_file
    echo '{}' >"$WORK/expiry.json"
    for name in certificate registration; do
        open_file="$dir/incidents/open/$name.json"
        [[ -s "$open_file" ]] || continue
        jq -c --arg n "$name" --slurpfile r "$open_file" '.[$n] = $r[0]' "$WORK/expiry.json" \
            >"$WORK/expiry.next" && mv -f -- "$WORK/expiry.next" "$WORK/expiry.json" ||
            fail 1 "cannot read the open $name incident of $domain"
    done
    result="$(jq -cn --slurpfile in "$WORK/input.json" --slurpfile cur "$WORK/current.json" \
        --slurpfile incident "$WORK/incident.json" --slurpfile expiry "$WORK/expiry.json" \
        --argjson failed_to_open "$FAILED_SLOTS_TO_OPEN" --argjson window "$DEDUP_WINDOW" \
        --argjson expiry_warning "$EXPIRY_WARNING_DAYS" --argjson expiry_critical "$EXPIRY_CRITICAL_DAYS" \
        "$TRANSITION" 2>"$WORK/jq.err")" ||
        fail 1 "state transition failed for $domain: $(head -c 300 "$WORK/jq.err")"
    [[ -n "$result" ]] || fail 1 "state transition produced nothing for $domain"

    if [[ "$(jq -r '.result' <<<"$result")" == "duplicate" ]]; then
        jq -c --arg d "$domain" --arg s "$slot" '{result, domain: $d, slot: $s, checks}' <<<"$result"
        return 0
    fi

    # Order matters for a crash between writes: history, then incident and
    # notifications, then current.json (which holds the deduplication
    # index). A replay after a crash finds the incident already open or
    # already recovered and does not repeat it.
    local day history_line action record id note change
    day="$(date -u -d "@$received" '+%Y-%m-%d')"
    jq -c '.history[]' <<<"$result" >>"$dir/history/$day.jsonl" || fail 1 "cannot append history"

    action="$(jq -r '.incident.action // ""' <<<"$result")"
    if [[ -n "$action" ]]; then
        record="$(jq -c '.incident.record' <<<"$result")"
        case "$action" in
            open | update)
                atomic_write "$incident_file" <<<"$record" || fail 1 "cannot write incident"
                ;;
            recover)
                id="$(jq -r '.incident_id | gsub("[^a-z0-9.-]"; "_")' <<<"$record")"
                atomic_write "$dir/incidents/history/$id.json" <<<"$record" &&
                    rm -f -- "$incident_file" || fail 1 "cannot close incident"
                ;;
        esac
    fi
    while IFS= read -r change; do
        [[ -n "$change" ]] || continue
        name="$(jq -r '.name' <<<"$change")"
        [[ "$name" == certificate || "$name" == registration ]] || fail 1 "unexpected incident $name"
        action="$(jq -r '.action' <<<"$change")"
        record="$(jq -c '.record' <<<"$change")"
        case "$action" in
            open | update)
                atomic_write "$dir/incidents/open/$name.json" <<<"$record" ||
                    fail 1 "cannot write the $name incident"
                ;;
            recover)
                id="$(jq -r '.incident_id | gsub("[^a-z0-9.-]"; "_")' <<<"$record")"
                atomic_write "$dir/incidents/history/$id.json" <<<"$record" &&
                    rm -f -- "$dir/incidents/open/$name.json" || fail 1 "cannot close the $name incident"
                ;;
        esac
    done < <(jq -c '.expiry_incidents[]' <<<"$result")
    while IFS= read -r note; do
        [[ -n "$note" ]] || continue
        printf -v name '%010d-%s.json' "$received" \
            "$(jq -r '"\(.incident_id)-\(.event)" | gsub("[^a-z0-9.-]"; "_")' <<<"$note")"
        atomic_write "$ROOT/notifications/pending/$name" <<<"$note" ||
            fail 1 "cannot queue notification"
    done < <(jq -c '.notifications[]' <<<"$result")

    jq -c '.current' <<<"$result" | atomic_write "$dir/current.json" || fail 1 "cannot write current state"

    retention "$dir" "$received"
    jq -c --arg d "$domain" --arg s "$slot" \
        '{result, domain: $d, slot: $s, checks, current_checks, late_checks,
          primary_status, incident: (.incident.action // null),
          expiry_incidents: [.expiry_incidents[] | {check: .name, action}],
          notifications: (.notifications | length)}' <<<"$result"
}

# retention DIR NOW: history days, recovered incidents, pending notifications.
retention() {
    local dir="$1" now="$2" cutoff file
    cutoff="$(date -u -d "@$((now - HISTORY_DAYS * 86400))" '+%Y-%m-%d')"
    for file in "$dir"/history/*.jsonl; do
        [[ -e "$file" ]] || continue
        local day="${file##*/}"
        [[ "${day%.jsonl}" < "$cutoff" ]] && rm -f -- "$file"
    done
    find "$dir/incidents/history" -name '*.json' -mtime +"$INCIDENT_HISTORY_DAYS" -delete 2>/dev/null
    # No sender reads the queue until the integration stage: keep it bounded.
    local -a pending=()
    mapfile -t pending < <(find "$ROOT/notifications/pending" -maxdepth 1 -name '[0-9]*.json' | sort)
    local excess=$((${#pending[@]} - PENDING_MAX))
    ((excess > 0)) && rm -f -- "${pending[@]:0:excess}"
    return 0
}

# ------------------------------------------------------------------- reads

# Shared read projection: one current.json plus its incidents -> summary.
readonly SUMMARY='
def iso: if . == null then null else todate end;
def freshness($check; $now):
  if $check == null then "awaiting"
  elif $check.next_slots == null then "unknown"
  elif $now > ($check.next_slots[-1] + $grace) then "stale"
  else "fresh" end;
def ok: . == "PASS" or . == "OBSERVED";
. as $s
| {domain: $s.domain,
   primary: (if $s.primary == null then null else
             {status: $s.primary.status, reason: $s.primary.reason,
              slot: ($s.primary.slot | iso),
              last_success_slot: ($s.primary.last_success_slot | iso),
              consecutive_failed: $s.primary.consecutive_failed} end),
   freshness: freshness($s.checks.https; $now),
   endpoint_issues: [$s.checks | to_entries[] | .value.observations[]
                     | select((.outcome | ok) | not)
                     | select((.check == "https" and .endpoint == $s.primary_endpoint) | not)
                     | {check, endpoint, target, outcome, reason}],
   last_observation: ([$s.checks[]] | max_by(.slot)
                      | if . == null then null else
                        {slot: (.slot | iso), received_at: (.received_at | iso),
                         probe_label} end),
   open_incidents: [$open[] | {incident_id, check, severity: (.severity // "CRITICAL"),
                               since_slot, summary}]}'

readonly DETAIL='
def iso: if . == null then null else todate end;
# Incident records are named field by field, so a field added to the
# stored record never reaches operators without a review.
def incident: {incident_id, domain, check, condition, probe_id, probe_label,
               severity: (.severity // "CRITICAL"),
               peak_severity: (.peak_severity // .severity // "CRITICAL"),
               expires_at, days_remaining,
               since_slot, opened_at, recovered_slot, recovered_at, summary,
               evidence: [.evidence[]? | {slot, reason}],
               timeline: [.timeline[]? | {event, slot, recorded_at, detail}]};
def freshness($check; $now):
  if $check.next_slots == null then "unknown"
  elif $now > ($check.next_slots[-1] + $grace) then "stale"
  else "fresh" end;
. as $s
| $summary + {
   endpoints: $s.endpoints, primary_endpoint: $s.primary_endpoint,
   checks: [$checks[] as $name | $s.checks[$name] | select(. != null)
            | {check: $name, slot: (.slot | iso), received_at: (.received_at | iso),
               probe_label, config_revision, freshness: freshness(.; $now),
               next_due: (.next_slots[0]? | iso), observations}],
   expiry: {
     certificate: ([$s.checks.tls.observations[]?
                    | select(.endpoint == $s.primary_endpoint and .evidence.days_remaining != null)]
                   | min_by(.evidence.days_remaining)
                   | if . == null then null else
                     {expires_at: .evidence.expires_at, days_remaining: .evidence.days_remaining,
                      outcome, checked_at: .observed_at} end),
     registration: ($s.checks.registration.observations[0]?
                    | if . == null then null else
                      {outcome, expires_at: .evidence.expires_at,
                       days_remaining: .evidence.days_remaining, checked_at: .observed_at,
                       error: .evidence.error} end)},
   incidents: {open: [$open[] | incident],
               recent: ($recent[0] | sort_by(.recovered_at) | reverse | .[:10] | map(incident))}}'

checks_json='["dns","https","tls","http","mail_dns","registration"]'

# open_incidents DIR: the open incidents as a JSON array, in a fixed
# order (availability, certificate, registration).
open_incidents() {
    local dir="$1/incidents/open" name files=()
    readable_dir "$dir"
    for name in availability certificate registration; do
        [[ -s "$dir/$name.json" ]] && files+=("$dir/$name.json")
    done
    ((${#files[@]})) || { echo '[]'; return 0; }
    jq -cs . -- "${files[@]}"
}

summary_of() {
    local dir="$1" now="$2" open
    open="$(open_incidents "$dir")" || return 1
    jq -c --argjson now "$now" --argjson grace "$STALE_GRACE" --argjson open "$open" \
        "$SUMMARY" "$dir/current.json"
}

parse_now() {
    NOW="$(date -u '+%s')"
    while [[ $# -gt 0 ]]; do
        case "$1" in
            --now)
                [[ "${2:-}" =~ ^[0-9]{1,12}$ ]] || fail 2 "--now needs epoch seconds"
                NOW="$2"; shift 2 ;;
            *) fail 2 "unknown option: $1" ;;
        esac
    done
}

# A state directory that exists but cannot be listed is an error (exit 1,
# 503 to operators), never "no domains" or "unknown domain": a glob or a
# test in it would otherwise quietly find nothing. Only a directory that
# does not exist yet means nothing has been recorded.
readable_dir() {
    [[ -e "$1" ]] || return 0
    [[ -d "$1" && -r "$1" && -x "$1" ]] || fail 1 "cannot read $1"
}

# Reads hold the lock shared, so a read never sees a write half done
# (an open incident listed, then removed by apply before it is read).
# The lock file is opened read-only: the operator service runs with the
# state directory read-only and must not create anything in it. A writer
# holds the lock only for one apply; a read that cannot get it within
# READ_LOCK_WAIT fails (503 to operators) instead of reading a changing
# state.
#
# apply creates and takes the lock before it creates any domain state.
# So with no lock file, nothing has been published: READ_STATE=empty and
# the caller answers "no domains" without scanning. If domains/ exists
# without a lock, the lock is looked for once more (a first apply may
# have just created both), and otherwise the store is not one this
# backend wrote: unavailable (exit 1), never read unlocked.
read_lock() {
    READ_STATE="locked"
    readable_dir "$ROOT"
    if [[ ! -e "$ROOT/lock" ]]; then
        if [[ ! -e "$ROOT/domains" ]]; then
            READ_STATE="empty"
            return 0
        fi
        [[ -e "$ROOT/lock" ]] || fail 1 "domain state exists without its lock file"
    fi
    exec 9<"$ROOT/lock" || fail 1 "cannot open $ROOT/lock for reading"
    flock -s -w "$READ_LOCK_WAIT" 9 || fail 1 "domain state is locked by a writer"
}

cmd_list() {
    parse_now "$@"
    read_lock
    [[ "$READ_STATE" == "locked" ]] || { jq -cn '{domains: []}'; return 0; }
    readable_dir "$ROOT"
    readable_dir "$ROOT/domains"
    local dir rows=""
    for dir in "$ROOT"/domains/*/; do
        dir="${dir%/}"
        readable_dir "$dir"
        [[ -s "$dir/current.json" ]] || continue
        rows+="$(summary_of "$dir" "$NOW")"$'\n' || fail 1 "cannot read ${dir##*/}"
    done
    printf '%s' "$rows" | jq -cs '{domains: sort_by(.domain)}'
}

cmd_show() {
    local domain="${1:-}"
    shift || true
    [[ "$domain" =~ $DOMAIN_RE ]] || fail 2 "show needs a lowercase .com domain"
    parse_now "$@"
    read_lock
    [[ "$READ_STATE" == "locked" ]] || fail 3 "unknown domain $domain"
    local dir="$ROOT/domains/$domain" open summary recent
    readable_dir "$ROOT"
    readable_dir "$ROOT/domains"
    readable_dir "$dir"
    [[ -s "$dir/current.json" ]] || fail 3 "unknown domain $domain"
    summary="$(summary_of "$dir" "$NOW")" || fail 1 "cannot read $domain"
    open="$(open_incidents "$dir")" || fail 1 "cannot read the open incidents of $domain"
    # Recovered incidents, newest 10 by file time, read through a file:
    # the list can exceed one command-line argument.
    # Global, not local: the EXIT trap runs after this function returns.
    RECENT_FILE="$(mktemp)" || fail 1 "cannot create a temporary file"
    trap 'rm -f -- "$RECENT_FILE"' EXIT
    find "$dir/incidents/history" -maxdepth 1 -name '*.json' -printf '%T@ %p\n' 2>/dev/null |
        sort -rn | head -n 10 | cut -d' ' -f2- | xargs -r -d '\n' cat -- | jq -cs . >"$RECENT_FILE" ||
        fail 1 "cannot read incident history for $domain"
    jq -c --argjson now "$NOW" --argjson grace "$STALE_GRACE" --argjson open "$open" \
        --argjson summary "$summary" --slurpfile recent "$RECENT_FILE" --argjson checks "$checks_json" \
        "$DETAIL" "$dir/current.json"
}

# -------------------------------------------------------------------- main

for tool in jq flock date find; do
    command -v "$tool" >/dev/null 2>&1 || fail 1 "required tool not found: $tool"
done

case "${1:-}" in
    apply) shift; [[ $# -eq 0 ]] || fail 2 "apply reads standard input only"; cmd_apply ;;
    list) shift; cmd_list "$@" ;;
    show) shift; cmd_show "$@" ;;
    *) fail 2 "usage: domain-backend.sh apply|list|show DOMAIN [--now EPOCH]" ;;
esac
