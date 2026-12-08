#!/bin/bash

# State of each monitored service (from SERVICES), filled by
# check_services() and added to the services result by
# check_failed_services(). Nothing is printed here: the Agent sends the
# result to the Master, and the CLI shows it through the terminal
# formatter.
declare -A SERVICE_STATES=()


# Print one service's state: RUNNING, STOPPED, FAILED, STARTING,
# STOPPING, UNKNOWN or NOT_INSTALLED.
service_state() {

    local service="$1"
    local current_service_status

    if ! systemctl cat "$service" >/dev/null 2>&1; then
        echo "NOT_INSTALLED"
        return
    fi

    current_service_status=$(systemctl is-active "$service" 2>/dev/null || true)

    case "$current_service_status" in
        active) echo "RUNNING" ;;
        inactive) echo "STOPPED" ;;
        failed) echo "FAILED" ;;
        activating) echo "STARTING" ;;
        deactivating) echo "STOPPING" ;;
        *) echo "UNKNOWN" ;;
    esac
}


# Characters a systemd unit name may contain. Anything else is reported
# as INVALID_NAME rather than passed to systemctl.
SERVICE_NAME_PATTERN='^[A-Za-z0-9@._-]+$'


# Print the entries of SERVICES, one per line, without glob expansion.
service_entries() {

    local -a entries=()

    read -r -a entries <<< "$SERVICES"

    if (( ${#entries[@]} > 0 )); then
        printf '%s\n' "${entries[@]}"
    fi
}


# State of one entry such as "cron|crond": the first alternative that is
# installed is checked; NOT_INSTALLED if none of them is.
service_entry_state() {

    local entry="$1"
    local name
    local -a names=()

    IFS='|' read -r -a names <<< "$entry"

    for name in "${names[@]}"; do
        if [[ ! "$name" =~ $SERVICE_NAME_PATTERN ]]; then
            echo "INVALID_NAME"
            return
        fi
    done

    for name in "${names[@]}"; do
        if systemctl cat "$name" >/dev/null 2>&1; then
            service_state "$name"
            return
        fi
    done

    echo "NOT_INSTALLED"
}


check_services() {

    local entry

    SERVICE_STATES=()

    while IFS= read -r entry; do
        [[ -n "$entry" ]] || continue
        # Reported under the first name, whichever alternative matched.
        SERVICE_STATES["${entry%%|*}"]="$(service_entry_state "$entry")"
    done < <(service_entries)
}


# Services status (alerting design D3, Agent 0.3.13):
#   CRITICAL  any unit has failed, or a monitored service is STOPPED or
#             FAILED: the admin asked for it to run
#   WARNING   the failed-unit query is unavailable, or a monitored
#             service is NOT_INSTALLED (the list does not
#             match this server), INVALID_NAME, STARTING, STOPPING or
#             UNKNOWN, so a check that cannot answer is never silent
#   OK        otherwise
# Sets SERVICE_STATUS without a subshell (runs every diagnostic cycle).
services_status() {

    local failed_units="$1"
    local state
    local status="OK"

    (( failed_units > 0 )) && status="CRITICAL"

    for state in "${SERVICE_STATES[@]}"; do
        case "$state" in
            RUNNING)
                ;;
            STOPPED|FAILED)
                status="CRITICAL"
                ;;
            *)
                [[ "$status" == "OK" ]] && status="WARNING"
                ;;
        esac
    done

    SERVICE_STATUS="$status"
}


check_failed_services() {

    local failed_services=0
    local failed_units=""
    local failed_output
    local failed_query_ok=true
    local unit_name_pattern='^[A-Za-z0-9@._:\\-]+$'
    local unit
    local service

    if ! failed_output=$(systemctl --failed --no-legend --no-pager --plain --full 2>/dev/null); then
        failed_query_ok=false
        failed_output=""
    fi

    while read -r unit _; do
        [[ -n "$unit" ]] || continue
        failed_services=$((failed_services + 1))

        # Show unit names only, without descriptions or unbounded output.
        if [[ "$unit" =~ $unit_name_pattern ]] &&
           (( ${#failed_units} + ${#unit} + 1 <= 1024 )); then
            failed_units+="${failed_units:+,}$unit"
        fi
    done <<< "$failed_output"

    services_status "$failed_services"
    if [[ "$failed_query_ok" == "false" ]]; then
        failed_services="unavailable"
        [[ "$SERVICE_STATUS" == "OK" ]] && SERVICE_STATUS="WARNING"
    fi

    create_result \
        "services" \
        "$RUN_TIMESTAMP" \
        "$SERVICE_STATUS"

    set_result_metric \
        "failed_services" \
        "$failed_services"

    if [[ -n "$failed_units" ]]; then
        set_result_metric "failed_unit_names" "$failed_units"
    fi

    # Monitored service states, one metric per service, so alerting can
    # tell which service changed.
    for service in "${!SERVICE_STATES[@]}"; do
        set_result_metric \
            "service_${service}" \
            "${SERVICE_STATES[$service]}"
    done
}
