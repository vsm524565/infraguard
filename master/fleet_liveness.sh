#!/bin/bash

# InfraGuard
# Master Fleet Liveness
#
# Marks each registered Agent online, stale or offline from the age of
# its last heartbeat, and records an event when the status changes.
# Run every 30 seconds by infraguard-fleet-liveness.timer; it can also
# be run by hand, optionally with a reference time in epoch seconds.
#
# The work is one pass in fleet_liveness.py, sharing the registry lock,
# event log and record format with receiver.py. This script stays the
# entry point so the systemd unit and its SELinux label are unchanged.

set -o errexit
set -o nounset
set -o pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

# INFRAGUARD_MASTER_STATE_DIR wins (tests, manual runs); otherwise
# MASTER_STATE_DIR from master.conf, as the receiver uses.
export INFRAGUARD_MASTER_STATE_DIR="${INFRAGUARD_MASTER_STATE_DIR:-${MASTER_STATE_DIR:-/var/lib/infraguard-master}}"

exec python3 "$SCRIPT_DIR/fleet_liveness.py" "$@"
