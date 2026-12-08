#!/bin/bash

# InfraGuard
# Terminal Formatter

format_result() {

    local component="${RESULT_METADATA["component"]}"
    local status="${RESULT_METADATA["status"]}"
    local service

    echo "Component : ${component^^}"
    echo "------------------------------"

    case "$component" in

        cpu)
            echo "CPU Usage       : ${RESULT_METRICS["usage_percent"]}%"
            ;;

        memory)
            echo "Memory Used     : ${RESULT_METRICS["used_mb"]} MB"
            echo "Memory Usage    : ${RESULT_METRICS["usage_percent"]}%"
            echo "Memory Total    : ${RESULT_METRICS["total_mb"]} MB"
            ;;

        disk)
            echo "Disk Used       : ${RESULT_METRICS["used"]}"
            echo "Disk Usage      : ${RESULT_METRICS["usage_percent"]}%"
            echo "Disk Available  : ${RESULT_METRICS["available"]}"
            echo "Disk Total      : ${RESULT_METRICS["total"]}"
            ;;

        processes)
            echo "CPU Cores       : ${RESULT_METRICS["cpu_cores"]}"
            echo "Load Average    : ${RESULT_METRICS["load_1"]}, ${RESULT_METRICS["load_5"]}, ${RESULT_METRICS["load_15"]}"
            echo "Load per CPU    : ${RESULT_METRICS["load_per_cpu"]}"
            echo "Total Processes : ${RESULT_METRICS["total_processes"]}"
            echo "Running         : ${RESULT_METRICS["running_processes"]}"
            echo "Zombie          : ${RESULT_METRICS["zombie_processes"]}"
            ;;

        network)
            echo "Total Interfaces : ${RESULT_METRICS["total_interfaces"]}"
            echo "Active Interfaces: ${RESULT_METRICS["active_interfaces"]}"
            echo "IPv4 Addresses   : ${RESULT_METRICS["ipv4_address_count"]}"
            echo "IPv6 Addresses   : ${RESULT_METRICS["ipv6_address_count"]}"
            echo "Interfaces       : ${RESULT_METRICS["interfaces"]}"
            echo "IPv4 Addresses   : ${RESULT_METRICS["ipv4_addresses"]}"
            echo "IPv6 Addresses   : ${RESULT_METRICS["ipv6_addresses"]}"
            echo "IPv4 Gateway     : ${RESULT_METRICS["default_ipv4_gateway"]}"
            echo "IPv4 Interface   : ${RESULT_METRICS["default_ipv4_interface"]}"
            echo "IPv6 Gateway     : ${RESULT_METRICS["default_ipv6_gateway"]}"
            echo "IPv6 Interface   : ${RESULT_METRICS["default_ipv6_interface"]}"
            ;;

        services)
            # Monitored services in the order they are configured,
            # each under its first name (see config/infraguard.conf).
            while IFS= read -r service; do
                service="${service%%|*}"
                printf '%-15s : %s\n' \
                    "$service" \
                    "${RESULT_METRICS["service_${service}"]:-UNKNOWN}"
            done < <(service_entries)
            echo "Failed units     : ${RESULT_METRICS["failed_services"]:-unavailable}"
            if [[ -n "${RESULT_METRICS["failed_unit_names"]:-}" ]]; then
                echo "Failed unit names: ${RESULT_METRICS["failed_unit_names"]}"
            fi
            ;;

        ports)
            echo "TCP Listening   : ${RESULT_METRICS["tcp_listening"]}"
            echo "UDP Bound       : ${RESULT_METRICS["udp_bound"]}"
            ;;

        clock)
            echo "Synchronized     : ${RESULT_METRICS["synchronized"]}"
            echo "Offset           : ${RESULT_METRICS["offset_seconds"]:-unknown} s"
            echo "Time Source      : ${RESULT_METRICS["time_source"]:-unknown}"
            ;;

        connectivity)
            echo "Gateway          : ${RESULT_METRICS["gateway_status"]}"
            echo "DNS              : ${RESULT_METRICS["dns_status"]}"
            echo "HTTPS            : ${RESULT_METRICS["internet_status"]}"
            ;;

    esac

    echo "Status            : $status"
}
