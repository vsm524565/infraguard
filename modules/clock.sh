#!/bin/bash

# Clock synchronisation state, from chrony (finding 9).
#
# The Agent starts even when no time server is reachable, so a server
# with an unsynchronised clock must be visible on the Master instead of
# simply missing. The Master accepts signed messages only within
# 5 minutes of its own clock; this check warns well before that.
#
# One "chronyc -c tracking" call gives everything (CSV, one line):
#
#   1 ref ID, 2 time source, 3 stratum, 4 ref time, 5 system time offset
#   (seconds), ..., 14 leap status
#
# Leap status is "Not synchronised" until chrony has a usable source.
# chronyc answers this read-only query for any local user, so the Agent
# needs no extra privileges.

# Offset (whole seconds, either direction) that is reported CRITICAL.
CLOCK_OFFSET_CRITICAL="${CLOCK_OFFSET_CRITICAL:-60}"

# TIME_SYNC_MODE comes from agent.conf (finding 5). With "existing" the
# host may run systemd-timesyncd or ntpd instead of chrony, so when
# chrony does not answer, the state comes from timedatectl: synchronised
# only if a time service is active (NTP=yes) and the kernel reports a
# synchronised clock. That source has no offset or server name. In the
# default chrony mode there is no such fallback: after chrony stops, the
# kernel keeps saying "synchronised" for hours, which would hide it.
CLOCK_TIME_SYNC_MODE="${TIME_SYNC_MODE:-chrony}"


# Set CLOCK_SYNCHRONIZED (yes, no or unknown), CLOCK_OFFSET and
# CLOCK_SOURCE from chrony. Never fails: an unreadable state is
# reported as unknown.
read_clock_state() {

    local tracking
    local fields=()

    CLOCK_SYNCHRONIZED="unknown"
    CLOCK_OFFSET=""
    CLOCK_SOURCE=""

    if ! tracking="$(chronyc -c tracking 2>/dev/null)"; then
        if [[ "$CLOCK_TIME_SYNC_MODE" == "existing" ]]; then
            read_timedatectl_state
        fi
        return 0
    fi

    IFS=',' read -r -a fields <<< "$tracking"

    if (( ${#fields[@]} < 14 )); then
        return 0
    fi

    if [[ "${fields[13]}" == "Not synchronised" ]]; then
        CLOCK_SYNCHRONIZED="no"
        return 0
    fi

    CLOCK_SYNCHRONIZED="yes"

    if [[ "${fields[4]}" =~ ^-?[0-9]+(\.[0-9]+)?$ ]]; then
        CLOCK_OFFSET="${fields[4]}"
    fi

    # A host name or address; anything else is not reported.
    if [[ "${fields[1]}" =~ ^[A-Za-z0-9.:-]{1,253}$ ]]; then
        CLOCK_SOURCE="${fields[1]}"
    fi
}


# Set CLOCK_SYNCHRONIZED from timedatectl (any time service).
read_timedatectl_state() {

    local state

    state="$(timedatectl show -p NTP -p NTPSynchronized 2>/dev/null)" || return 0

    if [[ "$state" == *"NTP=yes"* && "$state" == *"NTPSynchronized=yes"* ]]; then
        CLOCK_SYNCHRONIZED="yes"
    elif [[ "$state" == *"NTPSynchronized="* ]]; then
        CLOCK_SYNCHRONIZED="no"
    fi
}


check_clock() {

    local offset_seconds

    read_clock_state

    CLOCK_STATUS="OK"

    if [[ "$CLOCK_SYNCHRONIZED" != "yes" ]]; then
        CLOCK_STATUS="WARNING"
    elif [[ -n "$CLOCK_OFFSET" ]]; then
        # Whole seconds of the absolute offset.
        offset_seconds="${CLOCK_OFFSET#-}"
        offset_seconds="${offset_seconds%%.*}"

        if (( 10#$offset_seconds >= CLOCK_OFFSET_CRITICAL )); then
            CLOCK_STATUS="CRITICAL"
        fi
    fi

    create_result \
        "clock" \
        "$RUN_TIMESTAMP" \
        "$CLOCK_STATUS"

    set_result_metric "synchronized" "$CLOCK_SYNCHRONIZED"

    if [[ -n "$CLOCK_OFFSET" ]]; then
        set_result_metric "offset_seconds" "$CLOCK_OFFSET"
    fi

    if [[ -n "$CLOCK_SOURCE" ]]; then
        set_result_metric "time_source" "$CLOCK_SOURCE"
    fi
}
