#!/bin/bash

# CPU usage from the kernel's own counters.
#
# The first line of /proc/stat holds the time all CPUs have spent in
# each state since boot (in clock ticks):
#
#   cpu  user nice system idle iowait irq softirq steal guest guest_nice
#
# Usage over an interval is the share of that interval not spent idle:
#
#   usage % = 100 * (total delta - idle delta) / total delta
#
# where idle = idle + iowait (waiting on disk is not CPU work) and
# total = the first eight fields (guest time is already counted inside
# user and nice, so adding it again would count it twice).
#
# This replaced parsing `top -bn1`: when the CPU was fully idle, top
# printed "0.0 ni,100.0 id" with no space, the idle field shifted, and
# an idle server was reported as 100% used (finding 23).

CPU_STAT_FILE="${INFRAGUARD_PROC_STAT:-/proc/stat}"
CPU_SAMPLE_SECONDS="${CPU_SAMPLE_SECONDS:-1}"


# Print "<idle> <total>" from the aggregate cpu line.
read_cpu_counters() {

    local label user nice system idle iowait irq softirq steal rest

    read -r label user nice system idle iowait irq softirq steal rest \
        < "$CPU_STAT_FILE" || return 1

    if [[ "$label" != "cpu" ]]; then
        echo "ERROR: Unexpected first line in $CPU_STAT_FILE." >&2
        return 1
    fi

    # Very old kernels have fewer fields; missing ones count as zero.
    printf '%s %s\n' \
        "$(( idle + ${iowait:-0} ))" \
        "$(( user + nice + system + idle + ${iowait:-0} + ${irq:-0} + ${softirq:-0} + ${steal:-0} ))"
}


check_cpu() {

    local idle_before total_before
    local idle_after total_after
    local idle_delta total_delta
    local usage_tenths

    read -r idle_before total_before < <(read_cpu_counters) || return 1

    # The measured interval. A stop signal may cut it short; the delta
    # below is still valid for however long it lasted.
    sleep "$CPU_SAMPLE_SECONDS" || true

    read -r idle_after total_after < <(read_cpu_counters) || return 1

    idle_delta=$(( idle_after - idle_before ))
    total_delta=$(( total_after - total_before ))

    if (( total_delta <= 0 )); then
        # No clock ticks passed (interval too short to measure):
        # report 0 rather than divide by zero.
        usage_tenths=0
    else
        # Tenths of a percent, rounded, using integer arithmetic only.
        usage_tenths=$(( (1000 * (total_delta - idle_delta) + total_delta / 2) / total_delta ))
    fi

    CPU_USAGE="$(( usage_tenths / 10 )).$(( usage_tenths % 10 ))"
    CPU_INT=$(( usage_tenths / 10 ))

    if (( CPU_INT < CPU_WARNING )); then
        CPU_STATUS="OK"
    elif (( CPU_INT < CPU_CRITICAL )); then
        CPU_STATUS="WARNING"
    else
        CPU_STATUS="CRITICAL"
    fi

    create_result \
        "cpu" \
        "$RUN_TIMESTAMP" \
        "$CPU_STATUS"

    set_result_metric \
        "usage_percent" \
        "$CPU_USAGE"
}
