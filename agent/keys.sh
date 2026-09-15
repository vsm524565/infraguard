#!/bin/bash

# InfraGuard
# Agent Cryptographic Keys

AGENT_CONFIG_DIR="${INFRAGUARD_CONFIG_DIR:-/etc/infraguard}"

AGENT_PRIVATE_KEY="$AGENT_CONFIG_DIR/agent.key"
AGENT_PUBLIC_KEY="$AGENT_CONFIG_DIR/agent.pub"

generate_agent_keypair() {

    if [[ -f "$AGENT_PRIVATE_KEY" || -f "$AGENT_PUBLIC_KEY" ]]; then

        if [[ -f "$AGENT_PRIVATE_KEY" && -f "$AGENT_PUBLIC_KEY" ]]; then
            echo "Agent key pair already exists."
            return 0
        fi

        echo "ERROR: Incomplete Agent key pair." >&2
        return 1
    fi

    umask 077

    openssl genpkey \
        -algorithm ED25519 \
        -out "$AGENT_PRIVATE_KEY"

    openssl pkey \
        -in "$AGENT_PRIVATE_KEY" \
        -pubout \
        -out "$AGENT_PUBLIC_KEY"

    chmod 600 "$AGENT_PRIVATE_KEY"
    chmod 644 "$AGENT_PUBLIC_KEY"

    echo "Agent key pair generated."
}
