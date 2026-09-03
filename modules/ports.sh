#!/bin/bash

check_listening_ports() {

    echo "TCP Listening Ports"

    ss -ltnH | awk '{print $4}' | sort -u | sed 's/^/  /'

    echo
    echo "UDP Bound Ports"

    ss -lunH | awk '{print $4}' | sort -u | sed 's/^/  /'
}
