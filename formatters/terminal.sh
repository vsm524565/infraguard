#!/bin/bash

# InfraGuard
# Terminal Formatter

format_cpu_result() {

    echo "CPU Usage  : ${RESULT_METRICS["usage_percent"]}%"
    echo "CPU Status : ${RESULT_METADATA["status"]}"
}
