#!/usr/bin/env bash

# InfraGuard — Agent results kept while the Master is unreachable
# (finding 10, agent/pending.sh): sequence numbers, what is kept, the
# limits, the sending order, and what happens to refused results.
# HTTP delivery is simulated; the real module and transport are used.

set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WORK="$(mktemp -d)"
trap 'chmod -R u+w "$WORK" 2>/dev/null; rm -rf -- "$WORK"' EXIT

passed=0
failed=0

pass() {
    echo "PASS: $1"
    passed=$((passed + 1))
}

fail() {
    echo "FAIL: $1"
    failed=$((failed + 1))
}

export INFRAGUARD_STATE_DIR="$WORK/state"
mkdir -m 0750 "$INFRAGUARD_STATE_DIR"

source "$ROOT/transport/http.sh"
source "$ROOT/agent/pending.sh"

# Load a fresh copy of the module state, as a restarted Agent would.
restart_agent() {
    PENDING_STATE_LOADED=false
    PENDING_SAVE_WARNED=false
    LAST_SEQUENCE=0
    LAST_STATUS=()
    load_pending_state
}

# Simulated delivery: each call takes the next outcome from OUTCOMES
# ("ok", "down" = connection refused, or an HTTP code) and records the
# message it was given.
OUTCOMES=()
send_message_http() {
    local outcome="${OUTCOMES[0]:-ok}"

    OUTCOMES=("${OUTCOMES[@]:1}")
    printf '%s\n' "$2" >> "$WORK/sent.log"

    case "$outcome" in
        ok)
            TRANSPORT_LAST_RC=0; TRANSPORT_LAST_HTTP_CODE=200; return 0 ;;
        down)
            TRANSPORT_LAST_RC=7; TRANSPORT_LAST_HTTP_CODE=000
            TRANSPORT_LAST_ERROR="Connectivity failure (curl exit=7)"; return 7 ;;
        *)
            TRANSPORT_LAST_RC=22; TRANSPORT_LAST_HTTP_CODE="$outcome"
            TRANSPORT_LAST_ERROR="Rejected by Master (HTTP $outcome)"; return 22 ;;
    esac
}

pending_count() {
    local files=("$PENDING_DIR"/*.json)
    [[ -e "${files[0]}" ]] && echo "${#files[@]}" || echo 0
}

clear_pending() {
    rm -rf -- "$PENDING_DIR" "$WORK/sent.log"
    reset_pending_counters
}

echo "=== PENDING RESULTS ==="

# 1 — Which failures keep a result.
for case in "7 000 yes" "28 000 yes" "52 000 yes" "22 503 yes" "22 500 yes" \
            "22 400 no" "22 403 no" "22 409 no" "99 000 no" \
            "60 000 yes" "90 000 yes" "35 000 yes" "111 000 yes"; do
    read -r rc code expected <<< "$case"
    TRANSPORT_LAST_RC="$rc"
    TRANSPORT_LAST_HTTP_CODE="$code"

    if is_master_unreachable; then actual=yes; else actual=no; fi

    [[ "$actual" == "$expected" ]] &&
        pass "curl exit $rc / HTTP $code: unreachable=$expected" ||
        fail "curl exit $rc / HTTP $code: unreachable=$expected (got $actual)"
done

# 2 — Sequence numbers.
restart_agent
next_sequence; first="$MESSAGE_SEQUENCE_NEXT"
next_sequence; second="$MESSAGE_SEQUENCE_NEXT"
now_ms=$(( ${EPOCHREALTIME//[!0-9]/} / 1000 ))

if (( second > first && first > now_ms - 5000 && first <= now_ms )) &&
   [[ "$(cat "$INFRAGUARD_STATE_DIR/diagnostic.sequence")" == "$second" ]]; then
    pass "Sequence increases, follows the clock in milliseconds, and is saved"
else
    fail "Sequence increases, follows the clock in milliseconds, and is saved ($first, $second, $now_ms)"
fi

ahead=$(( now_ms + 3600000 ))
echo "$ahead" > "$INFRAGUARD_STATE_DIR/diagnostic.sequence"
restart_agent
next_sequence

(( MESSAGE_SEQUENCE_NEXT == ahead + 1 )) &&
    pass "Clock stepped back: the saved value keeps the sequence increasing" ||
    fail "Clock stepped back: the saved value keeps the sequence increasing"

rm -f "$INFRAGUARD_STATE_DIR/diagnostic.sequence"
restart_agent
next_sequence

(( MESSAGE_SEQUENCE_NEXT >= now_ms )) &&
    pass "Saved value lost: the sequence continues from the clock" ||
    fail "Saved value lost: the sequence continues from the clock"

for damaged in "garbage" "0" "-5" "99999999999999999999" ""; do
    printf '%s\n' "$damaged" > "$INFRAGUARD_STATE_DIR/diagnostic.sequence"
    restart_agent

    if (( LAST_SEQUENCE == 0 )); then
        pass "Damaged sequence file '$damaged' ignored"
    else
        fail "Damaged sequence file '$damaged' ignored (LAST_SEQUENCE=$LAST_SEQUENCE)"
    fi
done

# 3 — Last status per component.
rm -f "$LAST_STATUS_FILE"
restart_agent

note_status cpu OK && changed_first=yes || changed_first=no
note_status cpu OK && changed_same=yes || changed_same=no
note_status cpu CRITICAL && changed_new=yes || changed_new=no

[[ "$changed_first $changed_same $changed_new" == "yes no yes" ]] &&
    pass "Change detection: unknown->OK changed, OK->OK not, OK->CRITICAL changed" ||
    fail "Change detection ($changed_first $changed_same $changed_new)"

note_status disk WARNING
save_last_status
restart_agent

[[ "${LAST_STATUS[cpu]:-} ${LAST_STATUS[disk]:-}" == "CRITICAL WARNING" ]] &&
    pass "Last statuses survive a restart" ||
    fail "Last statuses survive a restart"

before="$(stat -c %Y.%i "$LAST_STATUS_FILE")"
note_status cpu CRITICAL
save_last_status

[[ "$(stat -c %Y.%i "$LAST_STATUS_FILE")" == "$before" ]] &&
    pass "Nothing changed: last-status file not rewritten" ||
    fail "Nothing changed: last-status file not rewritten"

printf 'cpu=OK\nbad line\n../x=OK\ndisk=ok\nmemory=WARNING\n' > "$LAST_STATUS_FILE"
restart_agent

[[ "${#LAST_STATUS[@]} ${LAST_STATUS[cpu]:-} ${LAST_STATUS[memory]:-}" == "2 OK WARNING" ]] &&
    pass "Malformed last-status lines ignored" ||
    fail "Malformed last-status lines ignored (${!LAST_STATUS[*]})"

# 4 — Keeping and the 100-result limit.
clear_pending
PENDING_MAX_COUNT=3

for sequence in 11 12 13 14 15; do
    MESSAGE_SEQUENCE="$sequence"
    keep_pending "message-$sequence"
done

files=("$PENDING_DIR"/*.json)
names="$(printf '%s\n' "${files[@]##*/}" | cut -d- -f1 | sed 's/^0*//' | tr '\n' ' ')"

if [[ "$names" == "13 14 15 " ]] && (( PENDING_KEPT == 5 && PENDING_DISCARDED == 2 )) &&
   [[ "$(stat -c %a "$PENDING_DIR")" == "700" ]] &&
   [[ "$(cat "$PENDING_DIR"/*15-*.json)" == "message-15" ]]; then
    pass "Over the limit the oldest are dropped; directory 0700; message kept byte for byte"
else
    fail "Limit and storage ($names; kept $PENDING_KEPT, discarded $PENDING_DISCARDED)"
fi
PENDING_MAX_COUNT=100

[[ -z "$(find "$PENDING_DIR" -name '.*.tmp')" ]] &&
    pass "No temporary files left behind" ||
    fail "No temporary files left behind"

# 5 — Sending: order, stop when unreachable, refused and expired results.
clear_pending
mkdir -m 0700 "$PENDING_DIR"
now="$EPOCHSECONDS"
for sequence in 30 10 20; do
    printf 'message-%s' "$sequence" > "$PENDING_DIR/$(printf '%019d' "$sequence")-$now.json"
done

OUTCOMES=(ok down)
send_pending "http://mock"
rc=$?

if (( rc == 75 && PENDING_DELIVERED == 1 && PENDING_WAITING == 2 )) &&
   [[ "$(cat "$WORK/sent.log")" == $'message-10\nmessage-20' ]]; then
    pass "Oldest sent first; Master down again: stop, two left waiting"
else
    fail "Oldest first and stop ($rc, delivered $PENDING_DELIVERED, waiting $PENDING_WAITING)"
    cat "$WORK/sent.log"
fi

reset_pending_counters
rm -f "$WORK/sent.log"
OUTCOMES=(409 ok)
send_pending "http://mock"
rc=$?

if (( rc == 0 && PENDING_DELIVERED == 1 && PENDING_REJECTED == 1 && PENDING_WAITING == 0 )) &&
   [[ "$(pending_count)" == 0 && "$PENDING_REJECT_REASON" == *"HTTP 409"* ]] &&
   [[ -n "$PENDING_FIRST_TIME" ]]; then
    pass "Refused (4xx) result discarded with its reason; the rest delivered"
else
    fail "Refused result handling ($rc, delivered $PENDING_DELIVERED, rejected $PENDING_REJECTED)"
fi

clear_pending
mkdir -m 0700 "$PENDING_DIR"
printf 'old' > "$PENDING_DIR/$(printf '%019d' 1)-$(( EPOCHSECONDS - 90000 )).json"
printf 'new' > "$PENDING_DIR/$(printf '%019d' 2)-$(( EPOCHSECONDS - 3600 )).json"
OUTCOMES=(ok)
send_pending "http://mock"

if [[ "$(cat "$WORK/sent.log")" == "new" ]] && (( PENDING_DISCARDED == 1 && PENDING_DELIVERED == 1 )); then
    pass "Result older than 23 h 50 min discarded, not sent"
else
    fail "Result older than 23 h 50 min discarded, not sent"
fi

clear_pending
send_pending "http://mock" && [[ ! -e "$WORK/sent.log" ]] &&
    pass "Nothing kept: nothing sent" ||
    fail "Nothing kept: nothing sent"

# The log line's times are UTC whatever the server's time zone (lab:
# Agent 0.3.11 and 0.3.12 on Debian and AlmaLinux set to IST printed
# local times labelled UTC). Servers set their zone in /etc/localtime
# and leave TZ unset; that case is run with IST mounted over
# /etc/localtime in a private mount namespace. An exported TZ is checked
# too.
kept_at=$(( EPOCHSECONDS - 600 ))
expected="$(date -u -d "@$kept_at" '+%Y-%m-%d %H:%M')"

delivered_time_in() {
    clear_pending
    mkdir -m 0700 "$PENDING_DIR"
    printf 'x' > "$PENDING_DIR/$(printf '%019d' 5)-$kept_at.json"
    OUTCOMES=(ok)
    send_pending "http://mock"
    printf '%s' "$PENDING_FIRST_TIME"
}

got="$(TZ=Asia/Kolkata delivered_time_in)"
[[ "$got" == "$expected" ]] &&
    pass "Delivered-result times in UTC with TZ=Asia/Kolkata exported" ||
    fail "Delivered-result times in UTC with TZ=Asia/Kolkata exported (got $got, expected $expected)"

zone=/usr/share/zoneinfo/Asia/Kolkata
if [[ -f "$zone" ]] && unshare -rm true 2>/dev/null; then
    export ROOT WORK kept_at zone
    got="$(unshare -rm env -u TZ bash -c '
        mount --bind "$zone" /etc/localtime || exit 1
        [[ "$(date +%Z)" == "IST" ]] || exit 1
        source "$ROOT/transport/http.sh"
        source "$ROOT/agent/pending.sh"
        send_message_http() { TRANSPORT_LAST_RC=0; return 0; }
        mkdir -p -m 0700 "$PENDING_DIR"
        printf x > "$PENDING_DIR/$(printf %019d 6)-$kept_at.json"
        send_pending http://mock
        printf "%s" "$PENDING_FIRST_TIME"
    ')"
    [[ "$got" == "$expected" ]] &&
        pass "Delivered-result times in UTC with /etc/localtime IST and TZ unset" ||
        fail "Delivered-result times in UTC with /etc/localtime IST and TZ unset (got $got, expected $expected)"
else
    echo "SKIP: /etc/localtime case needs unshare and Asia/Kolkata zone data"
fi
clear_pending

# 6 — A state directory that cannot be written does not stop the Agent.
clear_pending
chmod 0500 "$INFRAGUARD_STATE_DIR"
restart_agent
MESSAGE_SEQUENCE=50

if next_sequence 2> "$WORK/warn.log" && keep_pending "x" 2>> "$WORK/warn.log" &&
   (( $(grep -c 'Cannot write Agent state' "$WORK/warn.log") == 1 )); then
    pass "Unwritable state directory: Agent continues, one warning"
else
    fail "Unwritable state directory: Agent continues, one warning"
    cat "$WORK/warn.log"
fi
chmod 0750 "$INFRAGUARD_STATE_DIR"

# 7 — The service creates state files readable by its own user only
# (lab, Agent 0.3.11: a kept file was 0644 under the default umask).
grep -qx 'UMask=0077' "$ROOT/packaging/systemd/infraguard-agent.service" &&
    pass "Agent service sets UMask=0077" ||
    fail "Agent service sets UMask=0077"

echo
echo "=== RESULTS ==="
echo "Passed: $passed"
echo "Failed: $failed"

if (( failed != 0 )); then
    exit 1
fi

echo "PENDING RESULTS: PASS"
