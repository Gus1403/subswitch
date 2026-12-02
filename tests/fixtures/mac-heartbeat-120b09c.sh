#!/usr/bin/env bash
# Synthetic offline heartbeat shell fixture for sample parser tests.
platform=Darwin
failures=0
operational_failure=0
# Portable engineering observation runs even when liveness has failed. Its
# fixed SSH adapter never calls notify or executes incident operator commands.
if [[ "$platform" == Darwin ]]; then
    health_args=()
    (( failures > 0 )) && health_args+=(--service-unavailable)
    if ! /usr/bin/python3 "$(dirname "${BASH_SOURCE[0]}")/mac-health" "${health_args[@]}"; then
        operational_failure=1
    fi
fi

# Healthy: clear
printf "%s:%s\n" "$failures" "$operational_failure"
