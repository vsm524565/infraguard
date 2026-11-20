#!/bin/bash

# InfraGuard
# Agent Delayed Diagnostic Results (finding 10)
#
# While the Master cannot be reached, a diagnostic result whose status
# differs from the last status seen for its component is kept here and
# sent when the Master is back, before any new result. Results that
# repeat the previous status are not kept: the next cycle supersedes
# them. Design: docs/architecture/delayed-results.md.
#
# State, under the Agent's state directory (owned by the service user):
#   diagnostic.sequence   last sequence number used (protocol 2)
#   last-status           component=status, last status seen per component
#   pending/              one signed message per file, sent oldest first
#
# Everything here uses shell builtins on the normal path; a process is
# started only to rename or delete a kept file.

AGENT_STATE_DIR="${INFRAGUARD_STATE_DIR:-/var/lib/infraguard}"
PENDING_DIR="$AGENT_STATE_DIR/pending"
SEQUENCE_FILE="$AGENT_STATE_DIR/diagnostic.sequence"
LAST_STATUS_FILE="$AGENT_STATE_DIR/last-status"

# At most 100 results, each at most 23 h 50 min old when sent. The Master
# accepts 24 h; the margin covers clock offset and the time to send.
PENDING_MAX_COUNT="${INFRAGUARD_PENDING_MAX_COUNT:-100}"
PENDING_MAX_AGE="${INFRAGUARD_PENDING_MAX_AGE:-85800}"

LAST_SEQUENCE=0
PENDING_STATE_LOADED=false
PENDING_STATUS_CHANGED=false
PENDING_SAVE_WARNED=false
declare -gA LAST_STATUS=()

# Per-cycle results, read by agent/runtime.sh for logging.
reset_pending_counters() {
    PENDING_KEPT=0
    PENDING_DELIVERED=0
    PENDING_REJECTED=0
    PENDING_REJECT_REASON=""
    PENDING_DISCARDED=0
    PENDING_FIRST_KEPT=""
    PENDING_LAST_KEPT=""
    PENDING_FIRST_TIME=""
    PENDING_LAST_TIME=""
    PENDING_WAITING=0
}

reset_pending_counters


# Read the saved sequence and last statuses once per process. Damaged
# or missing files are not an error: the sequence falls back to the
# clock (next_sequence) and an unknown last status counts as a change.
load_pending_state() {
    local value component status

    [[ "$PENDING_STATE_LOADED" == "true" ]] && return 0
    PENDING_STATE_LOADED=true

    if [[ -r "$SEQUENCE_FILE" ]] && read -r value < "$SEQUENCE_FILE" &&
       [[ "$value" =~ ^[1-9][0-9]{0,18}$ ]]; then
        LAST_SEQUENCE="$value"
    fi

    if [[ -r "$LAST_STATUS_FILE" ]]; then
        while IFS='=' read -r component status; do
            if [[ "$component" =~ ^[a-z_]{1,32}$ && "$status" =~ ^[A-Z]{1,16}$ ]]; then
                LAST_STATUS["$component"]="$status"
            fi
        done < "$LAST_STATUS_FILE"
    fi

    return 0
}


# Report a state file that cannot be written, once per process. The
# Agent keeps working: the sequence still increases from the clock.
warn_state_save_failed() {
    if [[ "$PENDING_SAVE_WARNED" != "true" ]]; then
        PENDING_SAVE_WARNED=true
        echo "WARN: Cannot write Agent state in $AGENT_STATE_DIR ($1); delayed results may be incomplete." >&2
    fi
}


# Next diagnostic sequence into MESSAGE_SEQUENCE_NEXT: one more than the
# last, or the current time in milliseconds if that is larger. The time
# keeps it increasing if the saved value is lost (for example after a
# reinstall that keeps the Agent's key); the saved value keeps it
# increasing if the clock steps back.
next_sequence() {
    local now_ms="${EPOCHREALTIME//[!0-9]/}"

    now_ms="${now_ms:0:${#now_ms}-3}"

    if (( LAST_SEQUENCE + 1 > now_ms )); then
        MESSAGE_SEQUENCE_NEXT=$(( LAST_SEQUENCE + 1 ))
    else
        MESSAGE_SEQUENCE_NEXT="$now_ms"
    fi

    LAST_SEQUENCE="$MESSAGE_SEQUENCE_NEXT"

    { printf '%s\n' "$LAST_SEQUENCE" > "$SEQUENCE_FILE"; } 2>/dev/null ||
        warn_state_save_failed "diagnostic.sequence"

    return 0
}


# Record a component's status; true if it differs from the last one.
note_status() {
    local component="$1"
    local status="$2"

    if [[ "${LAST_STATUS[$component]:-}" == "$status" ]]; then
        return 1
    fi

    LAST_STATUS["$component"]="$status"
    PENDING_STATUS_CHANGED=true
    return 0
}


# Save the last statuses once per cycle, only when one changed.
save_last_status() {
    local component content=""
    local temp="$LAST_STATUS_FILE.tmp"

    [[ "$PENDING_STATUS_CHANGED" == "true" ]] || return 0
    PENDING_STATUS_CHANGED=false

    for component in "${!LAST_STATUS[@]}"; do
        content+="$component=${LAST_STATUS[$component]}"$'\n'
    done

    if ! { printf '%s' "$content" > "$temp" && mv -f -- "$temp" "$LAST_STATUS_FILE"; } 2>/dev/null; then
        warn_state_save_failed "last-status"
    fi

    return 0
}


# Kept files, oldest first, into PENDING_FILES. Names are
# <sequence, 19 digits>-<epoch seconds when kept>.json, so name order is
# sequence order, the order the Master requires.
list_pending() {
    local nullglob_was_set=false

    shopt -q nullglob && nullglob_was_set=true
    shopt -s nullglob
    PENDING_FILES=("$PENDING_DIR"/*.json)
    [[ "$nullglob_was_set" == "true" ]] || shopt -u nullglob

    return 0
}


# Keep the current signed message ($1) for delivery later.
keep_pending() {
    local message="$1"
    local name temp

    if [[ ! -d "$PENDING_DIR" ]] &&
       ! mkdir -m 0700 -- "$PENDING_DIR" 2>/dev/null; then
        warn_state_save_failed "pending/"
        return 0
    fi

    printf -v name '%019d-%d.json' "$MESSAGE_SEQUENCE" "$EPOCHSECONDS"
    temp="$PENDING_DIR/.$name.tmp"

    # Written under a temporary name and renamed, so a crash never
    # leaves half a message to be sent later.
    if ! { printf '%s' "$message" > "$temp" && mv -f -- "$temp" "$PENDING_DIR/$name"; } 2>/dev/null; then
        rm -f -- "$temp"
        warn_state_save_failed "pending/$name"
        return 0
    fi

    PENDING_KEPT=$(( PENDING_KEPT + 1 ))

    # Over the limit: drop the oldest.
    list_pending

    local excess=$(( ${#PENDING_FILES[@]} - PENDING_MAX_COUNT ))

    if (( excess > 0 )); then
        rm -f -- "${PENDING_FILES[@]:0:excess}"
        PENDING_DISCARDED=$(( PENDING_DISCARDED + excess ))
        list_pending
    fi

    # The rest of this cycle queues behind it, so a Master that comes
    # back mid-cycle never receives a newer sequence first.
    PENDING_WAITING=${#PENDING_FILES[@]}

    return 0
}


# Remember when the delivered results were kept (epoch seconds).
note_delivered_time() {
    [[ -n "$PENDING_FIRST_KEPT" ]] || PENDING_FIRST_KEPT="$1"
    PENDING_LAST_KEPT="$1"
}


# Format that range for the log line, in UTC like every other Agent log
# time. date -u, not printf %()T: the builtin follows the server's time
# zone (/etc/localtime), and setting TZ for it only works when TZ is
# exported (seen on Debian and AlmaLinux set to IST). Two processes,
# only when kept results were delivered.
format_delivered_times() {
    (( PENDING_DELIVERED > 0 )) || return 0

    PENDING_FIRST_TIME="$(date -u -d "@$PENDING_FIRST_KEPT" '+%Y-%m-%d %H:%M')" || PENDING_FIRST_TIME="?"
    PENDING_LAST_TIME="$(date -u -d "@$PENDING_LAST_KEPT" '+%Y-%m-%d %H:%M')" || PENDING_LAST_TIME="?"
}


# Send kept results, oldest first. Returns 0 when none is left, 75 when
# the Master is still unreachable (the rest stay for the next cycle).
# Delivered and refused (4xx) results are deleted; so are results too
# old for the Master to accept.
send_pending() {
    local endpoint="$1"
    local file name kept_at message

    list_pending

    for file in "${PENDING_FILES[@]}"; do
        name="${file##*/}"
        kept_at="${name#*-}"
        kept_at="${kept_at%.json}"

        if [[ ! "$kept_at" =~ ^[0-9]+$ ]] || (( EPOCHSECONDS - kept_at > PENDING_MAX_AGE )); then
            rm -f -- "$file"
            PENDING_DISCARDED=$(( PENDING_DISCARDED + 1 ))
            continue
        fi

        message=""
        IFS= read -r -d '' message < "$file" || true

        if send_message_http "$endpoint" "$message"; then
            rm -f -- "$file"
            PENDING_DELIVERED=$(( PENDING_DELIVERED + 1 ))
            note_delivered_time "$kept_at"
        elif is_master_unreachable; then
            list_pending
            PENDING_WAITING=${#PENDING_FILES[@]}
            format_delivered_times
            return 75
        else
            rm -f -- "$file"
            PENDING_REJECTED=$(( PENDING_REJECTED + 1 ))
            PENDING_REJECT_REASON="$TRANSPORT_LAST_ERROR"
        fi
    done

    PENDING_WAITING=0
    format_delivered_times
    return 0
}
