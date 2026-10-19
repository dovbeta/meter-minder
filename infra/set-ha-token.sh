#!/usr/bin/env bash
# On the Netcup host: store a Home Assistant long-lived token for meter-minder and restart it.
# The token is read without echo and never appears on the command line or in shell history.
#   ssh -t -i ~/.ssh/dovbeta_deploy root@89.58.27.95 bash /opt/meter-minder/src/infra/set-ha-token.sh
set -euo pipefail
ENV=/opt/meter-minder/.env.prod
read -rsp "Home Assistant token for meter-minder: " TOKEN
echo
[ ${#TOKEN} -ge 100 ] || { echo "That does not look like a long-lived token (too short)." >&2; exit 1; }
cp -p "$ENV" "/root/meter-minder.env.prod.bak-$(date +%Y%m%d%H%M%S)"
grep -v '^HA_TOKEN=' "$ENV" > "$ENV.new" || true
[ -z "$(tail -c 1 "$ENV.new")" ] || echo >> "$ENV.new"   # keep the last line intact
printf 'HA_TOKEN=%s\n' "$TOKEN" >> "$ENV.new"
chmod 600 "$ENV.new" && mv "$ENV.new" "$ENV"
cd /opt/meter-minder/src
podman-compose -f podman-compose.prod.yml down >/dev/null 2>&1 || true
podman-compose -f podman-compose.prod.yml up -d >/dev/null 2>&1
echo "Saved. meter-minder restarted; check https://meters.dovbeta.com in ~1 minute."
