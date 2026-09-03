#!/bin/bash

check_network() {

    TOTAL_INTERFACES=$(ip -br link | wc -l)

    ACTIVE_INTERFACES=$(ip -br link | awk '$2 == "UP" {count++} END {print count+0}')

    DEFAULT_ROUTE=$(ip route | awk '/^default/ {print $3, $5; exit}')

    read -r DEFAULT_GATEWAY DEFAULT_INTERFACE <<< "$DEFAULT_ROUTE"

    DEFAULT_IP=$(ip -4 -br addr show "$DEFAULT_INTERFACE" | awk '{print $3}' | cut -d/ -f1 | head -n1)

    if [[ -n "$DEFAULT_GATEWAY" && -n "$DEFAULT_INTERFACE" ]]; then
        NETWORK_STATUS="OK"
    else
        NETWORK_STATUS="WARNING"
    fi

    create_result \
        "network" \
        "$RUN_TIMESTAMP" \
        "$NETWORK_STATUS"

    set_result_metric "total_interfaces" "$TOTAL_INTERFACES"
    set_result_metric "active_interfaces" "$ACTIVE_INTERFACES"
    set_result_metric "default_interface" "$DEFAULT_INTERFACE"
    set_result_metric "ip_address" "$DEFAULT_IP"
    set_result_metric "default_gateway" "$DEFAULT_GATEWAY"
    set_result_metric "network_status" "$NETWORK_STATUS"
}
