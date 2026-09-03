#!/bin/bash

system_info() {
    echo "Hostname : $(hostname)"
    echo "Date     : $(date)"
    echo "Uptime   : $(uptime -p)"
}
