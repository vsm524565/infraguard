#!/bin/bash

# InfraGuard
# Master Enrollment

generate_enrollment_token() {

    local token_file="$1"

    local token
    token="$(openssl rand -hex 32)"

    umask 077

    printf '%s\n' "$token" > "$token_file"

    printf '%s\n' "$token"
}
