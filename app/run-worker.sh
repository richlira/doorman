#!/bin/bash
# Start (or restart) the Doorman worker with the same Diagrid app ID.
cd "$(dirname "$0")"
exec uv run diagrid dev run -f dev-doorman.yaml --approve
