#!/bin/bash
# Stop serial_bridge for certain and leave the motors stopped.
# Exit 0 = no bridge process left and "S" written to the ESP32.
PORT="${PORT:-/dev/esp32}"; P='argo_mini[ /]serial_bridge'
pkill -TERM -f "$P"; for _ in {1..20}; do pgrep -f "$P" >/dev/null || break; sleep 0.1; done   # clean exit, up to 2 s
pkill -KILL -f "$P"; fuser -s -k -KILL "$PORT" 2>/dev/null; sleep 0.3                          # force, and free the port
timeout 3 bash -c 'stty -F "$0" 115200 raw -echo -hupcl && printf "\nS\n" > "$0"' "$PORT"; sent=$?   # firmware keeps its last speed
! pgrep -f "$P" >/dev/null && [ "$sent" -eq 0 ]
