#!/bin/bash

# InfraGuard
# Linux Infrastructure Health Check
# Version: 0.2.4

set -o errexit
set -o nounset
set -o pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
RUN_TIMESTAMP=$(date '+%Y-%m-%d %H:%M:%S')

# Configuration
source "$SCRIPT_DIR/config/infraguard.conf"

# Core
source "$SCRIPT_DIR/core/results.sh"
source "$SCRIPT_DIR/formatters/terminal.sh"
source "$SCRIPT_DIR/formatters/log.sh"
source "$SCRIPT_DIR/formatters/json.sh"
source "$SCRIPT_DIR/protocol/json.sh"

# Agent
source "$SCRIPT_DIR/agent/identity.sh"

# Configuration validation
source "$SCRIPT_DIR/modules/config.sh"

if ! validate_config; then
    exit 2
fi

# Modules
source "$SCRIPT_DIR/modules/system_info.sh"
source "$SCRIPT_DIR/modules/cpu.sh"
source "$SCRIPT_DIR/modules/memory.sh"
source "$SCRIPT_DIR/modules/disk.sh"
source "$SCRIPT_DIR/modules/processes.sh"
source "$SCRIPT_DIR/modules/services.sh"
source "$SCRIPT_DIR/modules/network.sh"
source "$SCRIPT_DIR/modules/connectivity.sh"
source "$SCRIPT_DIR/modules/ports.sh"
source "$SCRIPT_DIR/modules/clock.sh"
source "$SCRIPT_DIR/modules/status.sh"
source "$SCRIPT_DIR/modules/cli.sh"

print_section() {
    echo
    echo "----- $1 -----"
}


echo "========================================"
echo "          INFRAGUARD v0.2.4"
echo "        Linux Health Diagnostics"
echo "========================================"

if [[ $# -eq 0 ]]; then
    show_menu
else
    run_check "$1"
fi

echo
echo "========================================"
