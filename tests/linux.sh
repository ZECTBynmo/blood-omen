#!/bin/sh
# Profile a Linux release binary in its own cgroup. The root and readers
# share its loopback and PID namespace but have separate CPU and RAM charges.
set -eu
: "${IMAGE:?Set IMAGE to a local Linux image with Python 3.9+ and the binary runtime libraries}"
binary=${OMEN_BIN:-bin/omen}
case "$binary" in /*) ;; *) binary="$PWD/$binary" ;; esac
test -x "$binary" || { echo "Missing executable $binary" >&2; exit 1; }

writers=${WRITERS:-2}
memory=${MEMORY:-1g}
rate=${RATE:-0}
idle=${IDLE:-2}
heartbeat=600000
if [ "${HEARTBEAT_SECONDS:-0}" != 0 ]; then heartbeat=30000; fi

run_container() {
    docker run --rm --pull=never --cap-drop ALL --read-only --security-opt no-new-privileges \
        -v "$binary:/opt/omen:ro" "$@"
}

edge=$(run_container -d --network none --ulimit nofile=140000:140000 \
    --memory "$memory" --memory-swap "$memory" \
    ${EDGE_CPUS:+--cpuset-cpus="$EDGE_CPUS"} ${CPU_QUOTA:+--cpus="$CPU_QUOTA"} \
    --entrypoint /opt/omen "$IMAGE" --upstream 127.0.0.1:9110/hot \
    --heartbeat-ms "$heartbeat" --writers "$writers" --fanout-rate "$rate" \
    --listen 127.0.0.1:9120 --listen 127.0.0.1:9121 --listen 127.0.0.1:9122 --listen 127.0.0.1:9123 \
    --listen 127.0.0.1:9124 --listen 127.0.0.1:9125 --listen 127.0.0.1:9126 --listen 127.0.0.1:9127)
trap 'docker stop -t 20 "$edge" >/dev/null' EXIT
run_container --network "container:$edge" --pid "container:$edge" --ulimit nofile=65536:65536 \
    ${READER_CPUS:+--cpuset-cpus="$READER_CPUS"} --tmpfs /tmp:rw,size=32m \
    -e OMEN_BIN=/opt/omen -e OMEN_ISOLATED_EDGE=1 -v "$PWD/tests:/tests:ro" \
    --entrypoint python3 "$IMAGE" -B /tests/load.py "$@" --edges 1 --ports 8 --profile \
    --writers "$writers" --rate "$rate" --idle "$idle" --heartbeat-seconds "${HEARTBEAT_SECONDS:-0}"
