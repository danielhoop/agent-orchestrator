#!/bin/sh
# Start from this directory regardless of where the launcher was invoked.
cd -- "$(dirname -- "$0")" || exit 1
exec python3 agent_orchestrator.py
