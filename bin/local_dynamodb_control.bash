#!/usr/bin/env bash
exec bash "$(dirname "$0")/local_service.bash" dynamodb "${1:-status}"
