#!/usr/bin/env bash
# Install / update Home Assistant on the Netcup host (run from the repo root in Git Bash).
#
#   infra/homeassistant/deploy.sh            pull the image, (re)start HA on 127.0.0.1:8123
#   infra/homeassistant/deploy.sh --public   also publish https://ha.dovbeta.com via Caddy
#                                            (only after onboarding and once DNS points here)
#
# The seed configuration.yaml is copied only if the server has none; HA's own config and
# database in /opt/homeassistant/config are never overwritten.
set -euo pipefail

HOST="${DEPLOY_HOST:-root@89.58.27.95}"
KEY="${DEPLOY_KEY:-$HOME/.ssh/dovbeta_deploy}"
DIR=/opt/homeassistant
HERE="$(cd "$(dirname "$0")" && pwd)"
SSH=(ssh -i "$KEY" -o BatchMode=yes "$HOST")
PUBLIC=0
[ "${1:-}" = "--public" ] && PUBLIC=1

"${SSH[@]}" "mkdir -p $DIR/config && chmod 700 $DIR"
"${SSH[@]}" "cat > $DIR/podman-compose.yml" < "$HERE/podman-compose.yml"
"${SSH[@]}" "test -f $DIR/config/configuration.yaml || cat > $DIR/config/configuration.yaml" < "$HERE/configuration.yaml"
"${SSH[@]}" "cat > $DIR/ha.caddy" < "$HERE/ha.caddy"

"${SSH[@]}" bash -s -- "$DIR" "$PUBLIC" <<'REMOTE'
set -euo pipefail
DIR=$1 PUBLIC=$2
# one deploy/pull at a time on the whole host (shared lock, see the host notes)
exec 9>/run/lock/dovbeta-deploy.lock
if ! flock -n 9; then
  echo ">>> Another deploy is running on the server, waiting up to 30 min..."
  flock -w 1800 9 || { echo "Gave up waiting for the other deploy" >&2; exit 1; }
fi
cd "$DIR"
podman network exists ha-link || podman network create ha-link >/dev/null
podman pull -q ghcr.io/home-assistant/home-assistant:stable >/dev/null
podman-compose -f podman-compose.yml down >/dev/null 2>&1 || true
for i in 1 2 3; do podman-compose -f podman-compose.yml up -d >/dev/null 2>&1 && break; sleep 3; done

for i in $(seq 1 60); do
  curl -fsS -o /dev/null http://127.0.0.1:8123/ 2>/dev/null && break
  sleep 3
done
curl -fsS -o /dev/null -w "HA http %{http_code}\n" http://127.0.0.1:8123/ || { echo "HA did not come up"; podman logs --tail 40 homeassistant_homeassistant_1; exit 1; }
podman exec homeassistant_homeassistant_1 python -c "import homeassistant.const as c; print('HA', c.__version__)"

if [ "$PUBLIC" = 1 ] && ! cmp -s ha.caddy /etc/caddy/conf.d/homeassistant.caddy; then
  cp ha.caddy /etc/caddy/conf.d/homeassistant.caddy
  caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile >/dev/null
  systemctl reload caddy
  echo "caddy site ha.dovbeta.com enabled"
fi
REMOTE
