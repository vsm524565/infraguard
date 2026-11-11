#!/bin/bash

check_listening_ports() {

    local tcp_ports
    local udp_ports

    tcp_ports=$(ss -ltnH | awk '{print $4}' | sort -u | paste -sd ',' -)
    udp_ports=$(ss -lunH | awk '{print $4}' | sort -u | paste -sd ',' -)

    create_result \
        "ports" \
        "$RUN_TIMESTAMP" \
        "OK"

    set_result_metric "tcp_listening" "$tcp_ports"
    set_result_metric "udp_bound" "$udp_ports"
}
