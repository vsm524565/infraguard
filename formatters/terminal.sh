#!/bin/bash

# InfraGuard
# Terminal Formatter

format_result() {

    local component="${RESULT_METADATA["component"]}"
    local status="${RESULT_METADATA["status"]}"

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
            echo "Interface        : ${RESULT_METRICS["default_interface"]}"
            echo "IP Address       : ${RESULT_METRICS["ip_address"]}"
            echo "Gateway          : ${RESULT_METRICS["default_gateway"]}"
            ;;

        connectivity)
            echo "Gateway          : ${RESULT_METRICS["gateway_status"]}"
            echo "DNS              : ${RESULT_METRICS["dns_status"]}"
            echo "Internet         : ${RESULT_METRICS["internet_status"]}"
            ;;

    esac

    echo "Status            : $status"
}