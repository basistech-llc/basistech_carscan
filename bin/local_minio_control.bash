#!/usr/bin/env bash
exec bash "$(dirname "$0")/local_service.bash" minio "${1:-status}"
