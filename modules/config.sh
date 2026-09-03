#!/bin/bash

validate_config() {

    # CPU thresholds
    if ! [[ "$CPU_WARNING" =~ ^[0-9]+$ ]] ||
       ! [[ "$CPU_CRITICAL" =~ ^[0-9]+$ ]]; then
        echo "ERROR: CPU thresholds must be numeric."
        return 1
    fi

    if (( CPU_WARNING >= CPU_CRITICAL )); then
        echo "ERROR: CPU_WARNING must be lower than CPU_CRITICAL."
        return 1
    fi

    # Memory thresholds
    if ! [[ "$MEMORY_WARNING" =~ ^[0-9]+$ ]] ||
       ! [[ "$MEMORY_CRITICAL" =~ ^[0-9]+$ ]]; then
        echo "ERROR: Memory thresholds must be numeric."
        return 1
    fi

    if (( MEMORY_WARNING >= MEMORY_CRITICAL )); then
        echo "ERROR: MEMORY_WARNING must be lower than MEMORY_CRITICAL."
        return 1
    fi

    # Disk thresholds
    if ! [[ "$DISK_WARNING" =~ ^[0-9]+$ ]] ||
       ! [[ "$DISK_CRITICAL" =~ ^[0-9]+$ ]]; then
        echo "ERROR: Disk thresholds must be numeric."
        return 1
    fi

    if (( DISK_WARNING >= DISK_CRITICAL )); then
        echo "ERROR: DISK_WARNING must be lower than DISK_CRITICAL."
        return 1
    fi

    return 0
}
