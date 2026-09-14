#!/bin/bash

# InfraGuard
# JSON Serialization Helper

json_escape() {
    python3 -c '
import json
import sys

value = sys.stdin.read()
print(json.dumps(value), end="")
'
}
