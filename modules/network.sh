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

    echo "Total Interfaces  : ${TOTAL_INTERFACES}"
    echo "Active Interfaces : ${ACTIVE_INTERFACES}"
    echo "Default Interface : ${DEFAULT_INTERFACE:-NONE}"
    echo "IP Address        : ${DEFAULT_IP:-NONE}"
    echo "Default Gateway   : ${DEFAULT_GATEWAY:-NONE}"
    echo "Network Status    : ${NETWORK_STATUS}"
}
