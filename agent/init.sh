#!/bin/bash

# InfraGuard
# Agent Initialization

set -o errexit
set -o nounset
set -o pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

source "$SCRIPT_DIR/identity.sh"
source "$SCRIPT_DIR/keys.sh"

initialize_agent() {

    initialize_agent_identity
    generate_agent_keypair

    echo "InfraGuard Agent initialized."
    echo "Agent ID: $AGENT_RUNTIME_ID"
    echo "Hostname: $AGENT_RUNTIME_HOSTNAME"
    echo "Version: $AGENT_RUNTIME_VERSION"
}

initialize_agent
