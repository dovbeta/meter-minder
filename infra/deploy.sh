#!/usr/bin/env bash
# Deploy a committed version to the Netcup host (run from the repo root in Git Bash).
#
#   infra/deploy.sh               deploy HEAD (must be committed and pushed)
#   infra/deploy.sh <commit>      deploy / roll back to a specific commit
#   infra/deploy.sh --dry-run     only show what is deployed and what would change
#
# Server layout: /opt/meter-minder/{src,data,.env.prod}. data/ and .env.prod are never touched.
set -euo pipefail

HOST="${DEPLOY_HOST:-root@89.58.27.95}"
KEY="${DEPLOY_KEY:-$HOME/.ssh/dovbeta_deploy}"
DIR=/opt/meter-minder
SSH=(ssh -i "$KEY" -o BatchMode=yes "$HOST")

DRY=0
REF=HEAD
for a in "$@"; do
  case "$a" in
    --dry-run) DRY=1 ;;
    *) REF="$a" ;;
  esac
done

COMMIT=$(git rev-parse --verify "$REF^{commit}")
git fetch -q origin
if ! git branch -r --contains "$COMMIT" | grep -q .; then
  echo "Commit $COMMIT is not pushed to origin. Push first." >&2
  exit 1
fi
DEPLOYED=$("${SSH[@]}" "cat $DIR/.deployed_commit 2>/dev/null || echo none")
echo "deployed: $DEPLOYED"
echo "target:   $COMMIT  $(git log -1 --format=%s "$COMMIT")"
if [ "$DEPLOYED" != none ] && git cat-file -e "$DEPLOYED" 2>/dev/null; then
  git --no-pager diff --stat "$DEPLOYED" "$COMMIT"
fi
"${SSH[@]}" "test -f $DIR/.env.prod" || { echo "Missing $DIR/.env.prod on the server (see README, Deploy)." >&2; exit 1; }
[ "$DRY" = 1 ] && exit 0

echo "--- uploading"
git archive --format=tar "$COMMIT" | "${SSH[@]}" "set -e; rm -rf $DIR/src.new; mkdir -p $DIR/src.new $DIR/data; tar -x -C $DIR/src.new"

echo "--- building and restarting"
"${SSH[@]}" bash -s -- "$DIR" "$COMMIT" <<'REMOTE'
set -euo pipefail
DIR=$1 COMMIT=$2
# One deploy on the whole server, of this or any other project, manual or from CI: two
# image builds at once do not fit in memory and the OOM killer takes one of them. Every
# deploy on the host takes this same lock
exec 9>/run/lock/dovbeta-deploy.lock
if ! flock -n 9; then
  echo ">>> Another deploy is running on the server, waiting up to 30 min..."
  flock -w 1800 9 || { echo "Gave up waiting for the other deploy" >&2; exit 1; }
fi
cd "$DIR/src.new"
podman build --network=host --format docker -q -t localhost/meter-minder:latest . >/dev/null

# backup the DB before swapping versions (keeps the last 14)
if [ -f "$DIR/data/meter_minder.db" ]; then
  mkdir -p "$DIR/backups"
  podman run --rm --user 0 -v "$DIR/data:/data:Z" -v "$DIR/backups:/backups:Z" localhost/meter-minder:latest \
    python -c "import sqlite3,time; s=sqlite3.connect('/data/meter_minder.db'); d=sqlite3.connect(time.strftime('/backups/meter_minder_%Y%m%d_%H%M%S.db')); s.backup(d)"
  ls -1t "$DIR"/backups/meter_minder_*.db | tail -n +15 | xargs -r rm -f
fi

if [ -d "$DIR/src" ]; then (cd "$DIR/src" && podman-compose -f podman-compose.prod.yml down >/dev/null 2>&1 || true); fi
rm -rf "$DIR/src.old"; [ -d "$DIR/src" ] && mv "$DIR/src" "$DIR/src.old"
mv "$DIR/src.new" "$DIR/src"
cd "$DIR/src"
for i in 1 2 3; do podman-compose -f podman-compose.prod.yml up -d >/dev/null 2>&1 && break; sleep 3; done

for i in $(seq 1 20); do
  curl -fsS http://127.0.0.1:8090/health >/dev/null 2>&1 && break
  sleep 2
done
curl -fsS http://127.0.0.1:8090/health || { echo "health check failed"; podman-compose -f podman-compose.prod.yml logs --tail 50 || true; exit 1; }
echo
test "$(curl -s -o /dev/null -w '%{http_code}' http://127.0.0.1:8090/api/meters)" = 401 || { echo "auth check failed"; exit 1; }

if ! cmp -s infra/meter-minder.caddy /etc/caddy/conf.d/meter-minder.caddy; then
  cp infra/meter-minder.caddy /etc/caddy/conf.d/meter-minder.caddy
  caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null
  systemctl reload caddy
  echo "caddy site updated"
fi
echo "$COMMIT" > "$DIR/.deployed_commit"
echo "deployed $COMMIT"
REMOTE
