#!/bin/bash

# InfraGuard
# Shared Diagnostic Pipeline

run_diagnostics() {

    check_cpu
    consume_diagnostic_result

    check_memory
    consume_diagnostic_result

    check_disk
    consume_diagnostic_result

    check_processes
    consume_diagnostic_result

    check_services
    check_failed_services
    consume_diagnostic_result

    check_network
    consume_diagnostic_result

    check_connectivity
    consume_diagnostic_result

    check_listening_ports
    consume_diagnostic_result
}
