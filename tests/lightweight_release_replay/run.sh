#!/bin/sh
set -eu

if [ "$#" -ne 2 ] || [ -z "${REPLAY_IMAGE:-}" ]; then
    echo "usage: REPLAY_IMAGE=LOCAL_IMAGE sh tests/lightweight_release_replay/run.sh INTEGRATION_TREE BARE_OBJECT_STORE < PRIVATE_MANIFEST" >&2
    exit 2
fi

fixture=$(cd "$(dirname "$0")" && pwd -P)
engine=$(cd "$1" && pwd -P)
objects=$(cd "$2" && pwd -P)
revision=$(GIT_CONFIG_GLOBAL=/dev/null GIT_CONFIG_NOSYSTEM=1 GIT_NO_LAZY_FETCH=1 \
    git --no-optional-locks -C "$engine" rev-parse --verify HEAD)

exec docker --config "$fixture" --host unix:///var/run/docker.sock run \
    --rm -i --pull never --network none --read-only --user 0:0 \
    --tmpfs /scratch:rw,nosuid,nodev,exec,mode=0700,size=536870912 \
    --mount "type=bind,src=$fixture,dst=/replay,readonly" \
    --mount "type=bind,src=$engine,dst=/integration,readonly" \
    --mount "type=bind,src=$objects,dst=/objects,readonly" \
    --entrypoint /usr/bin/python3 "$REPLAY_IMAGE" -I -B /replay/replay.py \
    --engine /integration --engine-revision "$revision" --objects /objects
