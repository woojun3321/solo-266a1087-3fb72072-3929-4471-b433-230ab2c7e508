#!/usr/bin/env bash
# One-command Docker Compose demo for the volume-directory cache work.
#
#   ./scripts/demo_compose.sh
#
# It brings up the api + ui stack (the same docker-compose.yml used by the
# platform), waits for the health check, then runs the stdlib-only scenario
# driver in --compose mode: the driver drives http://localhost:5000 (UI) and
# http://localhost:5001 (API) and performs the filesystem moves / directory
# replacement *inside the api container* via `docker compose exec`.
#
# A fresh demo-data volume is used by default so the handover start inside
# the scenario succeeds.  Set KEEP_DATA=1 to reuse an existing volume.
#
# Tear down afterwards with:  docker compose down -v
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"

# Some minimal environments install the static docker CLI under ~/.local/bin.
if [ -x "$HOME/.local/bin/docker" ]; then
  export PATH="$HOME/.local/bin:$PATH"
fi

if ! command -v docker >/dev/null 2>&1; then
  echo "docker CLI not found on PATH; install Docker / Docker Compose first." >&2
  exit 2
fi

echo ">> docker compose version"
docker compose version

if [ "${KEEP_DATA:-0}" != "1" ]; then
  echo ">> resetting demo volume for a clean run (docker compose down -v)"
  docker compose down -v --remove-orphans || true
fi

echo ">> docker compose up --build -d"
docker compose up --build -d

echo ">> waiting for api healthz on http://127.0.0.1:5001/healthz"
for _ in $(seq 1 90); do
  if curl -fsS http://127.0.0.1:5001/healthz >/dev/null 2>&1; then
    echo "api is healthy"
    break
  fi
  sleep 2
done
curl -fsS http://127.0.0.1:5001/healthz && echo

echo ">> waiting for UI on http://127.0.0.1:5000"
for _ in $(seq 1 30); do
  if curl -fsS http://127.0.0.1:5000/ >/dev/null 2>&1; then
    echo "ui is up"
    break
  fi
  sleep 1
done

echo ">> running scenario driver (54 checks; FS ops via docker compose exec)"
python3 "$REPO_DIR/scripts/verify_volume_cache.py" --compose "$@"

cat <<'EOF'

Demo finished.
  Page (original handover page): http://localhost:5000
  API state JSON:                http://localhost:5001/api/state
  Volume watcher status:         http://localhost:5001/api/volume-check

Manual filesystem demo inside the container:
  docker compose exec api sh -c 'mv /data/volumes/<task-id>.volume /data/demo-away/ ; mkdir -p /data/demo-away'
  docker compose exec api sh -c 'mv /data/demo-away/<task-id>.volume /data/volumes/'
  # read-failure simulation (works as root in the container):
  curl -X POST localhost:5001/api/volumes/directory-fault -H 'Content-Type: application/json' -d '{"mode":"error"}'
  curl -X POST localhost:5001/api/volumes/directory-fault -H 'Content-Type: application/json' -d '{"mode":"none"}'

Tear down:  docker compose down -v
EOF
