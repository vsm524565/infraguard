#!/bin/bash

# InfraGuard
# Shared Diagnostic Pipeline

# Run all diagnostic categories, stopping on internal pipeline errors.
run_diagnostics() {

    check_cpu || return $?
    consume_diagnostic_result || return $?

    check_memory || return $?
    consume_diagnostic_result || return $?

    check_disk || return $?
    consume_diagnostic_result || return $?

    check_processes || return $?
    consume_diagnostic_result || return $?

    check_services || return $?
    check_failed_services || return $?
    consume_diagnostic_result || return $?

    check_network || return $?
    consume_diagnostic_result || return $?

    check_connectivity || return $?
    consume_diagnostic_result || return $?

    check_listening_ports || return $?
    consume_diagnostic_result || return $?

    check_clock || return $?
    consume_diagnostic_result || return $?

    return 0
}
