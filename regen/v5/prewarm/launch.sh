#!/bin/bash
set -euo pipefail
# Preserve every step and environment setting up to the supervisor exec.
test "$(tail -n 1 /task/launch.sh)" = 'exec python3 -B /task/agent_harness_campaign.py'
export PM_RECONSTRUCT=0
source <(head -n -1 /task/launch.sh)
exec python3 -I -B /pre/start.py
