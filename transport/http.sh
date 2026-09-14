#!/bin/bash

# InfraGuard
# HTTP Transport

send_message_http() {

    local endpoint="$1"
    local message="$2"

    curl \
        --silent \
        --show-error \
        --fail \
        --request POST \
        --header "Content-Type: application/json" \
        --data "$message" \
        "$endpoint"
}
