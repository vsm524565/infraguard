#!/bin/bash

show_usage() {

    echo "Usage: $0 [OPTION]"
    echo
    echo "Individual Checks:"
    echo "  cpu            Check CPU"
    echo "  memory         Check memory"
    echo "  disk           Check disk"
    echo "  processes      Check processes"
    echo "  services       Check services"
    echo "  connectivity   Check connectivity"
    echo "  ports          Check listening ports"
    echo "  clock          Check clock synchronisation"
    echo
    echo "Groups:"
    echo "  system         Run system checks"
    echo "  network        Run network checks"
    echo "  all            Run full health check"
    echo
    echo "Other:"
    echo "  help           Show this help"
}


run_system_checks() {

    print_section "CPU"
    check_cpu
    consume_result

    print_section "MEMORY"
    check_memory
    consume_result

    print_section "DISK"
    check_disk
    consume_result

    print_section "PROCESSES"
    check_processes
    consume_result
}


run_service_checks() {

    print_section "SERVICES"
    check_services
    check_failed_services
    consume_result
}


run_network_checks() {
    print_section "NETWORK"
    check_network
    consume_result

    print_section "CONNECTIVITY"
    check_connectivity
    consume_result

    print_section "PORTS"
    check_listening_ports
    consume_result

}


run_all_checks() {

    system_info

    run_system_checks
    run_service_checks
    run_network_checks

    calculate_status \
        "$CPU_STATUS" \
        "$MEM_STATUS" \
        "$DISK_STATUS" \
        "$PROCESS_STATUS" \
        "$SERVICE_STATUS" \
        "$NETWORK_STATUS" \
        "$CONNECTIVITY_STATUS"

    print_summary

    set_exit_code
}

run_check() {

    case "$1" in

        all)
            run_all_checks
            ;;

	system)
	    run_system_checks
	
	    calculate_status \
	        "$CPU_STATUS" \
	        "$MEM_STATUS" \
	        "$DISK_STATUS" \
	        "$PROCESS_STATUS"
	
	    echo
	    echo "System Status: ${OVERALL_STATUS}"

	    set_exit_code
            ;;
        cpu)
            print_section "CPU"
            check_cpu
            consume_result
            calculate_status "$CPU_STATUS"
            set_exit_code
            ;;

        memory)
            print_section "MEMORY"
            check_memory
            consume_result
            calculate_status "$MEM_STATUS"
            set_exit_code
            ;;

        disk)
            print_section "DISK"
            check_disk
            consume_result
            calculate_status "$DISK_STATUS"
            set_exit_code
            ;;

        processes)
            print_section "PROCESSES"
            check_processes
            consume_result
            calculate_status "$PROCESS_STATUS"
            set_exit_code
            ;;

        services)
            run_service_checks
            calculate_status "$SERVICE_STATUS"
            set_exit_code
            ;;

        network)
            run_network_checks
            ;;
        connectivity)
            print_section "CONNECTIVITY"
            check_connectivity
            consume_result
            calculate_status "$CONNECTIVITY_STATUS"
            set_exit_code
            ;;

        ports)
            print_section "PORTS"
            check_listening_ports
            ;;

        clock)
            print_section "CLOCK"
            check_clock
            consume_result
            calculate_status "$CLOCK_STATUS"
            set_exit_code
            ;;

        help|-h|--help)
            show_usage
            ;;

        *)
            echo "Unknown option: $1"
            echo
            show_usage
            return 1
            ;;

    esac
}

show_menu() {

    while true; do

        echo
        echo "========================================"
        echo "        INFRAGUARD DIAGNOSTICS"
        echo "========================================"
        echo

        echo "SYSTEM"
        echo "  1. Full Health Check"
        echo "  2. System Checks"
        echo "  3. CPU"
        echo "  4. Memory"
        echo "  5. Disk"
        echo "  6. Processes"
        echo
        echo "SERVICES"
        echo "  7. Services"
        echo
        echo "NETWORK"
        echo "  8. Network Checks"
        echo "  9. Connectivity"
        echo " 10. Ports"
        echo
        echo "  0. Exit"
        echo

        read -rp "Select an option: " OPTION

        case "$OPTION" in
            1)  run_check all ;;
            2)  run_check system ;;
            3)  run_check cpu ;;
            4)  run_check memory ;;
            5)  run_check disk ;;
            6)  run_check processes ;;
            7)  run_check services ;;
            8)  run_check network ;;
            9)  run_check connectivity ;;
            10) run_check ports ;;

            0)
                echo "Exiting InfraGuard."
                return 0
                ;;

            *)
                echo "Invalid option. Please try again."
                ;;

        esac

        echo
        read -rp "Press Enter to continue..." _
    done
}
