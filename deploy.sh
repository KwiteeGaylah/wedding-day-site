#!/usr/bin/env bash
# Deploy (or update) the wedding site.  Run from this folder, in Git Bash / macOS / Linux:
#     ./deploy.sh            upload, build and restart the app; install the nginx site the first time
#     ./deploy.sh https      also get a Let's Encrypt certificate for the domain (after DNS points here)
#
# Safe to run again: it never touches data/ or .env on the server, and never edits other nginx sites.
set -euo pipefail

SERVER="${SERVER:?set SERVER, e.g. SERVER=root@203.0.113.10 ./deploy.sh}"
DOMAIN="${DOMAIN:-wedding.example.com}"
DIR="${DIR:-/opt/wedding}"
MODE="${1:-}"

cd "$(dirname "$0")"
echo "==> Uploading to $SERVER:$DIR"
tar czf - --exclude='__pycache__' --exclude='app/data' \
    Dockerfile docker-compose.yml .env.example app deploy \
  | ssh "$SERVER" "mkdir -p '$DIR' && tar xzf - -C '$DIR'"

echo "==> Building and starting on the server"
TURN_HOST="${TURN_HOST:-${SERVER#*@}}"
ssh "$SERVER" "DIR='$DIR' DOMAIN='$DOMAIN' MODE='$MODE' EMAIL='${EMAIL:-}' TURN_HOST='$TURN_HOST' bash -s" <<'REMOTE'
set -euo pipefail
cd "$DIR"
mkdir -p data
chown 10001:10001 data

if [ ! -f .env ]; then
  PW="$(openssl rand -base64 24 | tr -dc 'A-Za-z0-9' | head -c 20)"
  printf 'WEDDING_ADMIN_PASSWORD=%s\nWEDDING_SECRET=%s\nSECURE_COOKIE=1\n' "$PW" "$(openssl rand -hex 32)" > .env
  chmod 600 .env
  echo "    Created $DIR/.env with a random admin password."
  echo "    Read it with:  ssh <server> grep PASSWORD $DIR/.env"
fi

# live-camera relay settings (added once, kept on later deploys)
grep -q '^TURN_SECRET=' .env || echo "TURN_SECRET=$(openssl rand -hex 24)" >> .env
grep -q '^TURN_HOST=' .env || echo "TURN_HOST=$TURN_HOST" >> .env

# open the relay ports (idempotent)
if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
  ufw allow 3478/udp >/dev/null; ufw allow 3478/tcp >/dev/null; ufw allow 49160:49200/udp >/dev/null
fi

docker compose up -d --build --remove-orphans
docker image prune -f >/dev/null 2>&1 || true

if [ ! -f /etc/nginx/sites-available/wedding ]; then
  echo "    Installing nginx site for $DOMAIN"
  sed "s/wedding\.example\.com/$DOMAIN/g" deploy/nginx-wedding.conf > /etc/nginx/sites-available/wedding
  ln -sf /etc/nginx/sites-available/wedding /etc/nginx/sites-enabled/wedding
  nginx -t
  systemctl reload nginx
fi

ok=""
for i in $(seq 1 30); do
  if curl -fsS http://127.0.0.1:18090/healthz >/dev/null 2>&1; then ok=1; break; fi
  sleep 1
done
[ -n "$ok" ] || { echo "!! App did not become healthy. Logs:"; docker compose logs --tail 40; exit 1; }
curl -fsS -o /dev/null -H "Host: $DOMAIN" http://127.0.0.1/ && echo "    nginx -> app: OK"

if [ "$MODE" = "https" ]; then
  echo "==> Requesting certificate for $DOMAIN"
  if [ -n "${EMAIL:-}" ]; then REG=(-m "$EMAIL"); else REG=(--register-unsafely-without-email); fi
  certbot --nginx -d "$DOMAIN" --non-interactive --agree-tos "${REG[@]}" --redirect
  systemctl reload nginx
fi
REMOTE

echo "==> Done.  Site: http://$DOMAIN   Admin: http://$DOMAIN/admin"
