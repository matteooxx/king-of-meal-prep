#!/bin/sh
# Boot check of a built image (AI-HANDBOOK.md, "Path A: the project's own
# image"): a clean `docker build` proves nothing, the container must boot
# and answer. Runs on the host (CI: after "Build runtime image"):
#
#   sh scripts/container-smoke.sh IMAGE
#
# 1. A throw-away runtime directory (mode 0700, owned by uid 1000, the
#    image's user) and an empty datasets directory, as in Path A.
# 2. scripts/init-local-env.py, run in the image, writes app.env.
# 3. The container runs detached with Path A's variables, a read-only root,
#    a /tmp tmpfs, no capabilities and its port published on an ephemeral
#    127.0.0.1 port (so nothing else on the host can answer in its place).
# 4. /health must answer within 60 s with the database up (503 "degraded"
#    is accepted: the datasets directory is empty, so the nutrition check is
#    down). The database file itself, read-only, must be at the image's
#    db.SCHEMA_VERSION (PRAGMA user_version), and so must /health and the
#    "db init complete ... (schema v<n>)" log line.
# 5. In the running container: restore-backup.py --help, and the imports
#    of what only operators run (nutrition.bootstrap) or load lazily
#    (ai.tasks).
# On any failure the container log is printed. The container and the
# temporary directory are always removed; the exit status is kept.
# sudo is used only where Path A uses it: to give the runtime directory to
# uid 1000 (skipped when already uid 1000 or root). KING_SMOKE_PORT, when
# set, publishes on that fixed host port instead of an ephemeral one.
set -eu

IMAGE=${1:?usage: sh scripts/container-smoke.sh IMAGE}
PORT=${KING_SMOKE_PORT:-}
NAME="king-smoke-$$"
W=""
STARTED=""

fail() {
    echo "container-smoke: $*" >&2
    exit 1
}

cleanup() {
    status=$?
    trap - EXIT INT TERM
    if [ -n "$STARTED" ]; then
        if [ "$status" -ne 0 ]; then
            echo "container-smoke: FAILED (exit $status); container log:" >&2
            docker logs "$NAME" >&2 2>&1 || true
        fi
        docker rm -f "$NAME" >/dev/null 2>&1 || true
    fi
    if [ -n "$W" ] && [ -d "$W" ]; then
        # What the container wrote belongs to uid 1000: empty both
        # directories as that user, from the image, then remove the rest.
        docker run --rm -v "$W/runtime":/data/runtime:rw -v "$W/datasets":/data/datasets:rw \
            "$IMAGE" sh -c 'find /data/runtime /data/datasets -mindepth 1 -delete;
                            chmod 0777 /data/runtime /data/datasets' >/dev/null 2>&1 || true
        rm -rf "$W" || true
    fi
    exit "$status"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM

command -v docker >/dev/null 2>&1 || fail "docker not found"
command -v curl >/dev/null 2>&1 || fail "curl not found"
docker image inspect "$IMAGE" >/dev/null 2>&1 || fail "image $IMAGE not found; build it first"

W=$(mktemp -d "${TMPDIR:-/tmp}/king-smoke.XXXXXX")
mkdir -p "$W/runtime" "$W/datasets"
chmod 700 "$W/runtime"
uid=$(id -u)
if [ "$uid" -ne 1000 ]; then
    if [ "$uid" -eq 0 ]; then
        chown -R 1000:1000 "$W/runtime" "$W/datasets"
    else
        sudo chown -R 1000:1000 "$W/runtime" "$W/datasets"
    fi
fi

docker run --rm -v "$W/runtime":/data/runtime:rw "$IMAGE" \
    python scripts/init-local-env.py --output /data/runtime/app.env --force
# The runtime directory is uid 1000's; the docker CLI reads --env-file as
# this user, so take a copy (inside $W, mode 0700, removed with it).
(umask 077 && docker run --rm -v "$W/runtime":/data/runtime:ro "$IMAGE" \
    cat /data/runtime/app.env > "$W/app.env")

STARTED=1
docker run -d --name "$NAME" -p "127.0.0.1:$PORT:5002" \
    --env-file "$W/app.env" \
    -e APP_ENV_PATH=/data/runtime/app.env \
    -e ENV_MARKER_PATH=/data/runtime/.env-changed \
    -e DB_PATH=/data/runtime/data.db \
    -e DB_BACKUP_DIR=/data/runtime/backups \
    -e NUTRITION_DB=/data/datasets/nutrition.db \
    -v "$W/runtime":/data/runtime:rw \
    -v "$W/datasets":/data/datasets:ro \
    --read-only \
    --tmpfs /tmp:rw,nosuid,nodev,size=128m,mode=1777 \
    --cap-drop ALL \
    --security-opt no-new-privileges:true \
    "$IMAGE" >/dev/null
# The host port docker chose (or KING_SMOKE_PORT): "127.0.0.1:49153" -> 49153.
PORT=$(docker port "$NAME" 5002/tcp | head -n 1 | sed 's/.*://')
case $PORT in ''|*[!0-9]*) fail "cannot read the published port" ;; esac

code=000
i=0
while [ "$i" -lt 60 ]; do
    [ "$(docker inspect -f '{{.State.Running}}' "$NAME" 2>/dev/null)" = true ] \
        || fail "the container stopped while booting"
    code=$(curl -s --max-time 5 -o "$W/health.json" -w '%{http_code}' "http://127.0.0.1:$PORT/health" || true)
    case $code in 200|503) break ;; esac
    i=$((i + 1))
    sleep 1
done
case $code in 200|503) ;; *) fail "/health did not answer within 60 s (last HTTP status $code)" ;; esac

version=$(docker exec "$NAME" python -c 'import db; print(db.SCHEMA_VERSION)') \
    || fail "cannot read db.SCHEMA_VERSION in the image"
# What the database file says, opened read-only (not what the code prints).
on_disk=$(docker exec "$NAME" python -c '
import os, sqlite3, sys
path = "/data/runtime/data.db"
if not os.path.isfile(path) or os.path.getsize(path) == 0:
    sys.exit("no database file at " + path)
connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
print(connection.execute("PRAGMA user_version").fetchone()[0])
') || fail "cannot read the schema version of /data/runtime/data.db"
[ "$on_disk" = "$version" ] || fail "data.db is at schema v$on_disk, the image expects v$version"
docker exec -i "$NAME" python -c '
import json, sys
health, version = json.load(sys.stdin), int(sys.argv[1])
assert health["checks"]["database"] is True, health
assert health["schema_version"] == version, health
' "$version" < "$W/health.json" || fail "/health is not ready at schema v$version (HTTP $code)"
docker logs "$NAME" 2>&1 | grep -F "db init complete" | grep -qF "(schema v$version)" \
    || fail "the log has no 'db init complete ... (schema v$version)' line"

root=$(curl -s --max-time 5 -o /dev/null -w '%{http_code}' "http://127.0.0.1:$PORT/" || true)
case $root in 2??|3??) ;; *) fail "/ answered HTTP $root" ;; esac

docker exec "$NAME" python scripts/restore-backup.py --help >/dev/null \
    || fail "scripts/restore-backup.py --help failed in the image"
docker exec "$NAME" python -c "import nutrition.bootstrap, ai.tasks" \
    || fail "nutrition.bootstrap or ai.tasks does not import in the image"

echo "container-smoke: $IMAGE boots at schema v$version (/health HTTP $code, / HTTP $root)"
