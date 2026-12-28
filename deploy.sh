#!/bin/sh
# Build the image and (re)start the container.  On borsch BIND defaults to the Tailscale IP,
# so the port is reachable over the tailnet only.
#   ./deploy.sh          -> port 8080
#   ./deploy.sh 8090     -> port 8090
#   BIND=0.0.0.0 ./deploy.sh   -> all interfaces (no auth — don't on a shared LAN)
set -e
PORT="${1:-8080}"
NAME=gtfo-ukraine
cd "$(dirname "$0")"
docker build -t "$NAME" .
docker rm -f "$NAME" >/dev/null 2>&1 || true
BIND="${BIND:-$(tailscale ip -4 2>/dev/null | head -n1)}"
BIND="${BIND:-127.0.0.1}"
docker run -d --name "$NAME" --restart unless-stopped -p "$BIND:$PORT:8080" "$NAME"
echo "up on http://$BIND:$PORT/"
