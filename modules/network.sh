#!/bin/bash

check_network() {

    local interface
    local state
    local ipv4_addresses
    local ipv6_addresses
    local interface_inventory=""
    local ipv4_inventory=""
    local ipv6_inventory=""
    local total_ipv4=0
    local total_ipv6=0
    local total_interfaces=0
    local active_interfaces=0

    while read -r interface state; do

        [[ -z "$interface" ]] && continue

        ((total_interfaces += 1))

        if [[ "$state" == "UP" ]]; then
            ((active_interfaces += 1))
        fi

        ipv4_addresses=$(ip -4 -o addr show dev "$interface" 2>/dev/null |
            awk '{print $4}' |
            paste -sd ',' -)

        ipv6_addresses=$(ip -6 -o addr show dev "$interface" 2>/dev/null |
            awk '{print $4}' |
            paste -sd ',' -)

        if [[ -n "$ipv4_addresses" ]]; then
            local ipv4_count
            ipv4_count=$(printf '%s\n' "$ipv4_addresses" | awk -F',' '{print NF}')
            ((total_ipv4 = total_ipv4 + ipv4_count))
        fi

        if [[ -n "$ipv6_addresses" ]]; then
            local ipv6_count
            ipv6_count=$(printf '%s\n' "$ipv6_addresses" | awk -F',' '{print NF}')
            ((total_ipv6 = total_ipv6 + ipv6_count))
        fi

        if [[ -n "$interface_inventory" ]]; then
            interface_inventory+=";"
        fi
        interface_inventory+="${interface}:${state}"

        if [[ -n "$ipv4_addresses" ]]; then
            if [[ -n "$ipv4_inventory" ]]; then
                ipv4_inventory+=";"
            fi
            ipv4_inventory+="${interface}=${ipv4_addresses}"
        fi

        if [[ -n "$ipv6_addresses" ]]; then
            if [[ -n "$ipv6_inventory" ]]; then
                ipv6_inventory+=";"
            fi
            ipv6_inventory+="${interface}=${ipv6_addresses}"
        fi

    done < <(ip -br link | awk '{print $1, $2}')

    local ipv4_default
    local ipv6_default

    ipv4_default=$(ip -4 route |
        awk '/^default/ {print $3, $5; exit}')

    ipv6_default=$(ip -6 route |
        awk '/^default/ {print $3, $5; exit}')

    local default_ipv4_gateway=""
    local default_ipv4_interface=""
    local default_ipv6_gateway=""
    local default_ipv6_interface=""

    read -r default_ipv4_gateway default_ipv4_interface <<< "$ipv4_default"
    read -r default_ipv6_gateway default_ipv6_interface <<< "$ipv6_default"

    if [[ -n "$default_ipv4_interface" || -n "$default_ipv6_interface" ]]; then
        NETWORK_STATUS="OK"
    else
        NETWORK_STATUS="WARNING"
    fi

    create_result \
        "network" \
        "$RUN_TIMESTAMP" \
        "$NETWORK_STATUS"

    set_result_metric "total_interfaces" "$total_interfaces"
    set_result_metric "active_interfaces" "$active_interfaces"
    set_result_metric "ipv4_address_count" "$total_ipv4"
    set_result_metric "ipv6_address_count" "$total_ipv6"
    set_result_metric "interfaces" "$interface_inventory"
    set_result_metric "ipv4_addresses" "$ipv4_inventory"
    set_result_metric "ipv6_addresses" "$ipv6_inventory"
    set_result_metric "default_ipv4_interface" "$default_ipv4_interface"
    set_result_metric "default_ipv4_gateway" "$default_ipv4_gateway"
    set_result_metric "default_ipv6_interface" "$default_ipv6_interface"
    set_result_metric "default_ipv6_gateway" "$default_ipv6_gateway"
}
