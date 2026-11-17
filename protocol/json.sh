#!/bin/bash

# InfraGuard
# JSON Serialization Helper
#
# The output must match Python's json.dumps(value) (ensure_ascii=True)
# byte for byte: the Master rebuilds the same JSON to verify each
# message signature, so any difference would reject the message.
#
# For printable ASCII (0x20-0x7E), json.dumps changes only two
# characters: \ becomes \\ and " becomes \". Bash does that itself, with
# no new process. Anything else (control characters, non-ASCII text) is
# rare in Agent data and still goes through json.dumps, so its output is
# unchanged.
#
# This replaced starting python3 for every value: 172 Python start-ups
# per diagnostic cycle, most of the Agent's CPU cost (finding 16).


# Quote one value as a JSON string into JSON_QUOTED.
# Sets a variable instead of printing so callers need no $( ) subshell.
json_quote() {

    local value="$1"
    local LC_ALL=C

    # Any byte outside printable ASCII: let json.dumps handle it.
    if [[ "$value" == *[!\ -~]* ]]; then
        JSON_QUOTED="$(
            printf '%s' "$value" |
                python3 -c 'import json, sys; print(json.dumps(sys.stdin.read()), end="")'
        )" || return 1
        return 0
    fi

    value="${value//\\/\\\\}"
    value="${value//\"/\\\"}"

    JSON_QUOTED="\"$value\""
}


# Read a value on stdin and print it as a JSON string.
# Kept for existing callers of the form: printf '%s' "$x" | json_escape
json_escape() {

    local value=""

    # Read all of stdin, including newlines, without starting cat.
    IFS= read -r -d '' value || true

    json_quote "$value" || return 1
    printf '%s' "$JSON_QUOTED"
}
