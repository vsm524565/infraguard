#!/bin/bash

# InfraGuard
# Domain monitoring: bounded spool of observation documents
#
# Sourced by domain-dispatch.sh. Every probe document is kept here first
# and sent from here, oldest first, so one code path handles both normal
# delivery and delivery after an outage. Rules follow agent/pending.sh:
#
# - files are written under a temporary name and renamed, so a crash
#   never leaves half a document to send;
# - limits: SPOOL_MAX_COUNT files, SPOOL_MAX_BYTES in total, and
#   SPOOL_MAX_AGE seconds since a file was kept; the oldest go first;
# - the submitter gets one document on standard input. Exit 0 means
#   accepted (file deleted), 75 means try later (stop, keep the rest),
#   78 means the submitter's own configuration is broken (stop, keep
#   everything, reason logged as an error), anything else means refused
#   (file deleted, reason logged). A submitter that runs longer than
#   SPOOL_SUBMIT_TIMEOUT counts as 75.
#
# File names are <kept epoch, 10 digits>-<microseconds, 16 digits>-<domain>.json,
# so name order is the order in which they were kept.

SPOOL_MAX_COUNT="${INFRAGUARD_DOMAIN_SPOOL_MAX_COUNT:-1440}"
SPOOL_MAX_BYTES="${INFRAGUARD_DOMAIN_SPOOL_MAX_BYTES:-33554432}"
SPOOL_MAX_AGE="${INFRAGUARD_DOMAIN_SPOOL_MAX_AGE:-86400}"
SPOOL_SUBMIT_TIMEOUT="${INFRAGUARD_DOMAIN_SUBMIT_TIMEOUT:-30}"

SPOOL_FILES=()
SPOOL_KEPT=0
SPOOL_DROPPED=0
SPOOL_DELIVERED=0
SPOOL_REFUSED=0
SPOOL_LAST_REFUSAL=""
SPOOL_LAST_ERROR=""

spool_limits_valid() {
    [[ "$SPOOL_MAX_COUNT" =~ ^[1-9][0-9]{0,6}$ &&
        "$SPOOL_MAX_BYTES" =~ ^[1-9][0-9]{0,11}$ &&
        "$SPOOL_MAX_AGE" =~ ^[1-9][0-9]{0,8}$ &&
        "$SPOOL_SUBMIT_TIMEOUT" =~ ^[1-9][0-9]{0,3}$ ]]
}

# Kept files, oldest first, into SPOOL_FILES.
spool_list() {
    local nullglob_was_set=false
    shopt -q nullglob && nullglob_was_set=true
    shopt -s nullglob
    SPOOL_FILES=("$SPOOL_DIR"/[0-9]*.json)
    [[ "$nullglob_was_set" == "true" ]] || shopt -u nullglob
}

# spool_kept_at FILE: epoch seconds from the file name, or nothing.
spool_kept_at() {
    local name="${1##*/}"
    [[ "$name" =~ ^([0-9]{10})-[0-9]{16}-[a-z0-9.-]+\.json$ ]] && printf '%s' "${BASH_REMATCH[1]}"
}

# spool_keep SOURCE DOMAIN NOW: move a finished document into the spool.
spool_keep() {
    local source="$1" domain="$2" now="$3" micro name temp
    micro="${EPOCHREALTIME//[!0-9]/}"
    printf -v name '%010d-%016d-%s.json' "$now" "$((10#$micro))" "$domain"
    temp="$SPOOL_DIR/.$name.tmp"
    if ! { cp -- "$source" "$temp" && mv -f -- "$temp" "$SPOOL_DIR/$name"; } 2>/dev/null; then
        rm -f -- "$temp"
        return 1
    fi
    SPOOL_KEPT=$((SPOOL_KEPT + 1))
    spool_trim "$now"
}

# spool_trim NOW: drop expired files, then the oldest until under the
# count and byte limits.
spool_trim() {
    local now="$1" file kept_at total=0 size
    local -a keep=() sizes=()
    spool_list
    for file in "${SPOOL_FILES[@]}"; do
        kept_at="$(spool_kept_at "$file")"
        if [[ -z "$kept_at" ]] || ((now - kept_at > SPOOL_MAX_AGE)); then
            rm -f -- "$file"
            SPOOL_DROPPED=$((SPOOL_DROPPED + 1))
        else
            keep+=("$file")
        fi
    done
    ((${#keep[@]} > 0)) || { SPOOL_FILES=(); return 0; }

    mapfile -t sizes < <(stat -c '%s' -- "${keep[@]}" 2>/dev/null)
    for size in "${sizes[@]}"; do total=$((total + size)); done
    local i=0
    while ((${#keep[@]} - i > SPOOL_MAX_COUNT || total > SPOOL_MAX_BYTES)); do
        rm -f -- "${keep[i]}"
        total=$((total - ${sizes[i]:-0}))
        SPOOL_DROPPED=$((SPOOL_DROPPED + 1))
        i=$((i + 1))
    done
    SPOOL_FILES=("${keep[@]:i}")
}

# spool_flush SUBMITTER NOW: send kept files oldest first. Returns 0 when
# the spool is empty afterwards, 75 when delivery should be retried later,
# 78 when the submitter is misconfigured (SPOOL_LAST_ERROR says why).
spool_flush() {
    local submitter="$1" now="$2" file rc
    spool_trim "$now"
    for file in "${SPOOL_FILES[@]}"; do
        timeout "$SPOOL_SUBMIT_TIMEOUT" "$submitter" <"$file" \
            >/dev/null 2>"$SPOOL_DIR/.submit.err" 9>&-
        rc=$?
        case "$rc" in
            0)
                rm -f -- "$file"
                SPOOL_DELIVERED=$((SPOOL_DELIVERED + 1))
                ;;
            75 | 124)
                return 75
                ;;
            78)
                SPOOL_LAST_ERROR="$(head -c 300 "$SPOOL_DIR/.submit.err" | tr '\n' ' ')"
                return 78
                ;;
            *)
                SPOOL_LAST_REFUSAL="$(head -c 300 "$SPOOL_DIR/.submit.err" | tr '\n' ' ')"
                SPOOL_LAST_REFUSAL="${SPOOL_LAST_REFUSAL:-exit $rc}"
                rm -f -- "$file"
                SPOOL_REFUSED=$((SPOOL_REFUSED + 1))
                ;;
        esac
    done
    rm -f -- "$SPOOL_DIR/.submit.err"
    return 0
}
