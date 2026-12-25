#!/usr/bin/env bash
# Manage the two local services used by CarScan tests and development.
# Each checkout keeps separate data, logs and PID files for each server.
# Require both the expected command and ownership of the listening socket
# before accepting a server, so tests never reuse another project's port.
# Only stop a verified process started from this checkout.
set -eu
root=$(cd "$(dirname "$0")/.." && pwd)
data="$root/var/test-$1"
log="$root/logs/$1"
pidfile="$data/server.pid"
case "$1" in
    dynamodb)
        port=18431
        cmd=(java "-Djava.library.path=$root/bin/DynamoDBLocal_lib" -jar "$root/bin/DynamoDBLocal.jar"
             -sharedDb -dbPath "$data" -port "$port")
        ;;
    minio)
        port=18432
        export MINIO_ROOT_USER=minioadmin MINIO_ROOT_PASSWORD=minioadmin MINIO_API_CORS_ALLOW_ORIGIN="*"
        cmd=("$root/bin/minio" server --address "127.0.0.1:$port" --console-address 127.0.0.1:18433 "$data")
        ;;
    *) exit 2 ;;
esac
command -v lsof >/dev/null || { echo 'CarScan requires lsof.' >&2; exit 1; }
pid=$(cat "$pidfile" 2>/dev/null || true)
owned() {
    [[ "$pid" =~ ^[1-9][0-9]*$ ]] &&
        [[ $(ps -ww -p "$pid" -o command=) == *"$data"* ]] &&
        lsof -nP -a -p "$pid" -iTCP:"$port" -sTCP:LISTEN >/dev/null
}
ready() {
    owned && curl -s --noproxy '*' --max-time 2 "http://127.0.0.1:$port/" >/dev/null
}
start() {
    if ready; then return; fi
    if lsof -nP -iTCP:"$port" -sTCP:LISTEN; then
        echo "Refusing to use occupied port $port" >&2
        exit 1
    fi
    mkdir -p "$data" "$root/logs"
    "${cmd[@]}" >"$log.stdout" 2>"$log.stderr" </dev/null &
    pid=$!
    echo "$pid" >"$pidfile"
    for _ in {1..60}; do
        if ready; then return; fi
        kill -0 "$pid" 2>/dev/null || break
        sleep 0.5
    done
    echo "Startup failed. See $log.stderr and $log.stdout" >&2
    exit 1
}
stop() {
    if owned; then
        kill "$pid"
        for _ in {1..30}; do
            if ! kill -0 "$pid" 2>/dev/null; then return; fi
            sleep 0.2
        done
        echo "Server $pid still running" >&2
        exit 1
    fi
}
case "$2" in
    start) start ;;
    stop) stop ;;
    restart) stop; start ;;
    status|wait) ready ;;
    *) exit 2 ;;
esac
