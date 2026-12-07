#!/bin/bash

# InfraGuard
# Agent Runtime

set -o errexit
set -o nounset
set -o pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

source "$SCRIPT_DIR/identity.sh"
source "$SCRIPT_DIR/heartbeat.sh"
source "$SCRIPT_DIR/send_heartbeat.sh"
source "$SCRIPT_DIR/diagnostic.sh"
source "$SCRIPT_DIR/send_diagnostic.sh"


MASTER_ENDPOINT="${INFRAGUARD_MASTER_ENDPOINT:-${MASTER_ENDPOINT:-}}"
AGENT_RUNTIME_INTERVAL="${INFRAGUARD_RUNTIME_INTERVAL:-${RUNTIME_INTERVAL:-60}}"
AGENT_DIAGNOSTIC_INTERVAL="${INFRAGUARD_DIAGNOSTIC_INTERVAL:-${DIAGNOSTIC_INTERVAL:-300}}"
INFRAGUARD_MASTER_ENDPOINT="$MASTER_ENDPOINT"

RUNNING=true
SLEEP_PID=""

# DEBUG shows every heartbeat; INFO (default) shows start-up, one line per
# diagnostic cycle and delivery problems; WARN and ERROR show less.
AGENT_LOG_LEVEL="${INFRAGUARD_LOG_LEVEL:-${LOG_LEVEL:-INFO}}"

# Delivery state, so an outage is logged when it starts and when it
# ends instead of once per failed message.
DELIVERY_STATE="ok"
DELIVERY_FAILED_SINCE=0
DELIVERY_FAILED_COUNT=0
DELIVERY_LAST_REMINDER=0
DELIVERY_REMINDER_INTERVAL=600


# Print the numeric rank of a log level; unknown levels count as INFO.
log_level_rank() {
    case "$1" in
        DEBUG) echo 10 ;;
        INFO) echo 20 ;;
        WARN) echo 30 ;;
        ERROR) echo 40 ;;
        *) echo 20 ;;
    esac
}


# Log in UTC with a Z suffix, matching the protocol timestamps, so lines
# from Agents in different timezones can be compared directly.
log_runtime() {
    local level="$1"
    local message="$2"

    if (( $(log_level_rank "$level") < $(log_level_rank "$AGENT_LOG_LEVEL") )); then
        return 0
    fi

    printf '[%s] [%s] %s\n' \
        "$(date -u '+%Y-%m-%dT%H:%M:%SZ')" \
        "$level" \
        "$message"
}


# Record failed deliveries. Logs a WARN when the problem starts, then a
# reminder every DELIVERY_REMINDER_INTERVAL seconds while it lasts.
record_delivery_failure() {
    local failures="$1"
    local detail="$2"
    local now

    now="$(date +%s)"
    DELIVERY_FAILED_COUNT=$((DELIVERY_FAILED_COUNT + failures))

    if [[ "$DELIVERY_STATE" == "ok" ]]; then
        DELIVERY_STATE="failing"
        DELIVERY_FAILED_SINCE="$now"
        DELIVERY_LAST_REMINDER="$now"

        log_runtime "WARN" \
            "Master delivery failing: ${detail:-unknown error}. Retrying every cycle; next log when delivery recovers."
        return 0
    fi

    if (( now - DELIVERY_LAST_REMINDER >= DELIVERY_REMINDER_INTERVAL )); then
        DELIVERY_LAST_REMINDER="$now"

        log_runtime "WARN" \
            "Master delivery still failing after $((now - DELIVERY_FAILED_SINCE))s ($DELIVERY_FAILED_COUNT failed deliveries): ${detail:-unknown error}."
    fi
}


# Record a successful delivery and log the end of an outage, if any.
record_delivery_success() {
    if [[ "$DELIVERY_STATE" == "failing" ]]; then
        log_runtime "INFO" \
            "Master delivery restored after $(( $(date +%s) - DELIVERY_FAILED_SINCE ))s ($DELIVERY_FAILED_COUNT failed deliveries)."
    fi

    DELIVERY_STATE="ok"
    DELIVERY_FAILED_COUNT=0
}


handle_shutdown() {

    log_runtime "INFO" "Shutdown signal received."

    RUNNING=false

    # Wake the loop at once instead of after the rest of the interval.
    if [[ -n "$SLEEP_PID" ]]; then
        kill "$SLEEP_PID" 2>/dev/null || true
    fi
}


# Wait for the next cycle in a way a stop signal can interrupt.
# A plain foreground "sleep" that systemd kills returns 143, which
# errexit turned into the Agent's exit status on every normal stop.
wait_for_next_cycle() {
    local seconds="$1"

    sleep "$seconds" &
    SLEEP_PID=$!

    # "wait" returns early (non-zero) when a trapped signal arrives.
    wait "$SLEEP_PID" || true

    SLEEP_PID=""
}


# Warn, but keep running, when the clock is not synchronised. The Agent
# runs unprivileged and cannot step the clock; infraguard-time-sync.service
# (root) has already tried before the Agent started. Stopping here made
# the server disappear from the Master whenever no time server was
# reachable (finding 9). The clock diagnostic reports the state every
# cycle from now on.
report_clock_at_start() {

    read_clock_state

    if [[ "$CLOCK_SYNCHRONIZED" != "yes" ]]; then
        log_runtime "WARN" \
            "System clock is not synchronised (state: $CLOCK_SYNCHRONIZED); starting anyway. The Master rejects messages if the clock is more than 5 minutes off."
    fi
}


initialize_runtime() {

    report_clock_at_start

    initialize_agent_identity

    # A hand-edited value such as "60s" would otherwise stop the Agent
    # with an arithmetic error on its first cycle.
    if ! [[ "$AGENT_RUNTIME_INTERVAL" =~ ^[1-9][0-9]*$ &&
            "$AGENT_DIAGNOSTIC_INTERVAL" =~ ^[1-9][0-9]*$ ]]; then
        log_runtime "ERROR" \
            "RUNTIME_INTERVAL and DIAGNOSTIC_INTERVAL must be whole seconds of at least 1 (got '$AGENT_RUNTIME_INTERVAL' and '$AGENT_DIAGNOSTIC_INTERVAL')."
        return 1
    fi

    if [[ -z "$INFRAGUARD_MASTER_ENDPOINT" ]]; then
        log_runtime "ERROR" "Master endpoint is not configured."
        return 1
    fi

    log_runtime "INFO" "InfraGuard Agent runtime starting."
    log_runtime "INFO" "Agent ID: $AGENT_RUNTIME_ID"
    log_runtime "INFO" "Hostname: $AGENT_RUNTIME_HOSTNAME"
    log_runtime "INFO" "Version: $AGENT_RUNTIME_VERSION"
    log_runtime "INFO" "Heartbeat interval: ${AGENT_RUNTIME_INTERVAL}s"
    log_runtime "INFO" "Diagnostic interval: ${AGENT_DIAGNOSTIC_INTERVAL}s"
    log_runtime "INFO" "Master endpoint: $INFRAGUARD_MASTER_ENDPOINT"

    # The transport enforces the policy on every send; this only reports
    # it once. A policy problem is not fatal here: nothing is sent and
    # results are kept until the trust files are fixed.
    if load_transport_policy "$INFRAGUARD_MASTER_ENDPOINT"; then
        case "$INFRAGUARD_MASTER_ENDPOINT" in
            https://*)
                log_runtime "INFO" "Master transport: HTTPS, trusted certificate from $(dirname -- "$AGENT_TLS_POLICY_FILE")/master-ca.pem$( [[ " ${TRANSPORT_CURL_ARGS[*]} " == *" --pinnedpubkey "* ]] && echo ", public key pinned")."
                ;;
            *)
                log_runtime "WARN" "Master transport: plain HTTP (ALLOW_PLAIN_HTTP=yes, lab or migration only)."
                ;;
        esac
    else
        log_runtime "ERROR" "$TRANSPORT_LAST_ERROR Nothing is sent to the Master until this is fixed."
    fi
    log_runtime "INFO" "Log level: $AGENT_LOG_LEVEL"
}


run_heartbeat() {

    send_agent_heartbeat "$INFRAGUARD_MASTER_ENDPOINT"
}


# Run one diagnostic cycle. Logging is left to the caller, which knows
# whether a failure is a delivery problem or an internal error.
run_scheduled_diagnostics() {

    run_agent_diagnostic "$INFRAGUARD_MASTER_ENDPOINT"
}


# Log the outcome of a diagnostic cycle that had delivery failures.
report_diagnostic_delivery() {
    local attempts="${AGENT_DIAGNOSTIC_ATTEMPTS:-0}"
    local failures="${AGENT_DIAGNOSTIC_DELIVERY_FAILURES:-0}"
    local delivered=$((attempts - failures))

    if (( delivered == 0 )); then
        # Nothing got through: the Master is unreachable or rejecting
        # everything. Treat it as one ongoing delivery problem.
        record_delivery_failure "$failures" "$AGENT_DIAGNOSTIC_FIRST_ERROR"
    else
        # Some got through, so the Master is reachable but refused
        # specific results. That is a different problem; show it every
        # cycle until it is fixed.
        log_runtime "WARN" \
            "Diagnostics partly delivered: $delivered/$attempts. First error: ${AGENT_DIAGNOSTIC_FIRST_ERROR:-unknown}."
    fi
}


# Log what happened to results kept while the Master was unreachable
# (agent/pending.sh). Silent when there was nothing to keep or send.
report_pending_results() {
    if (( ${PENDING_DELIVERED:-0} > 0 )); then
        log_runtime "INFO" \
            "Delivered $PENDING_DELIVERED delayed result(s) kept between $PENDING_FIRST_TIME and $PENDING_LAST_TIME UTC."
    fi

    if (( ${PENDING_KEPT:-0} > 0 )); then
        log_runtime "INFO" \
            "Kept $PENDING_KEPT changed result(s) to send when the Master is reachable ($PENDING_WAITING waiting)."
    fi

    if (( ${PENDING_REJECTED:-0} > 0 )); then
        log_runtime "WARN" \
            "Master refused $PENDING_REJECTED delayed result(s); discarded. Last reason: ${PENDING_REJECT_REASON:-unknown}."
    fi

    if (( ${PENDING_DISCARDED:-0} > 0 )); then
        log_runtime "WARN" \
            "Discarded $PENDING_DISCARDED kept result(s) over the limit of $PENDING_MAX_COUNT results or $PENDING_MAX_AGE s."
    fi
}


# Seconds since boot, from the kernel's monotonic clock. Unlike the wall
# clock it never jumps: the Agent can start before time sync (finding 9),
# and a later chrony step must not shift or burst the schedule. Read
# with a builtin, so it starts no process.
AGENT_UPTIME_FILE="${INFRAGUARD_PROC_UPTIME:-/proc/uptime}"

monotonic_seconds() {
    local uptime _

    read -r uptime _ < "$AGENT_UPTIME_FILE" || return 1
    MONOTONIC_NOW="${uptime%%.*}"
}


# Move a task's due time on by whole intervals until it is in the future.
# Cycles are anchored to the schedule, not to when the work finished, so
# the time a cycle takes no longer adds up (finding 13: 63 s instead of
# 60 s). Slots that passed while work ran long are skipped, not run back
# to back; SCHEDULE_SKIPPED says how many.
#   $1 due time   $2 interval   $3 now
advance_schedule() {
    local due="$1"
    local interval="$2"
    local now="$3"

    SCHEDULE_SKIPPED=0
    SCHEDULE_NEXT=$(( due + interval ))

    if (( interval <= 0 )); then
        SCHEDULE_NEXT="$now"
    elif (( SCHEDULE_NEXT <= now )); then
        SCHEDULE_SKIPPED=$(( (now - SCHEDULE_NEXT) / interval + 1 ))
        SCHEDULE_NEXT=$(( SCHEDULE_NEXT + SCHEDULE_SKIPPED * interval ))
    fi
}


# Maintain monitoring schedules despite failed communication attempts.
# Heartbeats and diagnostics each have their own due time on the
# monotonic clock; between them the Agent sleeps until the earlier one.
run_runtime() {

    local next_heartbeat
    local next_diagnostic
    local wait_seconds
    local rc

    monotonic_seconds || return 1
    next_heartbeat="$MONOTONIC_NOW"
    next_diagnostic="$MONOTONIC_NOW"

    while [[ "$RUNNING" == "true" ]]; do

        monotonic_seconds || return 1

        if (( MONOTONIC_NOW >= next_heartbeat )); then

            if run_heartbeat; then
                record_delivery_success
                log_runtime "DEBUG" "Heartbeat delivered."
            else
                rc=$?

                if [[ "$RUNNING" != "true" ]]; then
                    # A stop signal also kills the child that was running
                    # (curl, a collector). That is a normal stop, not a fault.
                    break
                elif (( rc == 75 )); then
                    record_delivery_failure 1 "heartbeat: ${TRANSPORT_LAST_ERROR:-unknown error}"
                else
                    log_runtime "ERROR" \
                        "Heartbeat processing failed (exit=$rc)."
                    return "$rc"
                fi
            fi

            monotonic_seconds || return 1
            advance_schedule "$next_heartbeat" "$AGENT_RUNTIME_INTERVAL" "$MONOTONIC_NOW"
            next_heartbeat="$SCHEDULE_NEXT"

            if (( SCHEDULE_SKIPPED > 0 )); then
                log_runtime "WARN" \
                    "Heartbeat running late; skipped $SCHEDULE_SKIPPED scheduled run(s) (interval ${AGENT_RUNTIME_INTERVAL}s)."
            fi
        fi

        if (( MONOTONIC_NOW >= next_diagnostic )); then

            if run_scheduled_diagnostics; then
                record_delivery_success
                report_pending_results
                log_runtime "INFO" \
                    "Diagnostics delivered: ${AGENT_DIAGNOSTIC_ATTEMPTS:-0}/${AGENT_DIAGNOSTIC_ATTEMPTS:-0}."
            else
                rc=$?

                if [[ "$RUNNING" != "true" ]]; then
                    break
                elif (( rc == 75 )); then
                    report_pending_results
                    report_diagnostic_delivery
                else
                    log_runtime "ERROR" \
                        "Internal diagnostic failure (exit=$rc)."
                    return "$rc"
                fi
            fi

            monotonic_seconds || return 1
            advance_schedule "$next_diagnostic" "$AGENT_DIAGNOSTIC_INTERVAL" "$MONOTONIC_NOW"
            next_diagnostic="$SCHEDULE_NEXT"

            if (( SCHEDULE_SKIPPED > 0 )); then
                log_runtime "WARN" \
                    "Diagnostics running late; skipped $SCHEDULE_SKIPPED scheduled cycle(s) (interval ${AGENT_DIAGNOSTIC_INTERVAL}s)."
            fi
        fi

        if [[ "$RUNNING" != "true" ]]; then
            break
        fi

        # Sleep until whichever task is due first.
        if (( next_heartbeat < next_diagnostic )); then
            wait_seconds=$(( next_heartbeat - MONOTONIC_NOW ))
        else
            wait_seconds=$(( next_diagnostic - MONOTONIC_NOW ))
        fi

        # Already due (the other task ran long): no sleep, go round again.
        if (( wait_seconds > 0 )); then
            wait_for_next_cycle "$wait_seconds"
        fi

    done
}



main() {

    trap handle_shutdown SIGTERM SIGINT

    initialize_runtime

    run_runtime

    log_runtime "INFO" "InfraGuard Agent runtime stopped."
}


main "$@"
