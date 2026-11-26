#!/bin/bash
# Start one way of the voice agent plus its Cloudflare tunnel, then print the
# wss:// address to paste into the portal (it is also copied to the clipboard).
#
#   ./start.sh 2     Way 2: gpt-realtime-2 hears and speaks       (port 8101)  main
#   ./start.sh 1     Way 1: gpt-realtime-2 hears, MiniMax speaks  (port 8100)  backup
#
# Stop everything with Ctrl+C.

set -u
cd "$(dirname "$0")" || exit 1

case "${1:-}" in
  1) NAME="Way 1 (gpt-realtime-2 -> MiniMax voice)"; SERVER=e2e_server.py;          PORT=8100; METRICS=20242 ;;
  2) NAME="Way 2 (gpt-realtime-2 voice)";            SERVER=e2e_realtime_server.py; PORT=8101; METRICS=20241 ;;
  *) echo "Usage: ./start.sh 2   (main)   or   ./start.sh 1   (backup)"; exit 1 ;;
esac

PY=.venv/bin/python
[ -x "$PY" ] || { echo "Missing $PY. Set up the venv first."; exit 1; }
command -v cloudflared >/dev/null || { echo "cloudflared is not installed: brew install cloudflared"; exit 1; }
if lsof -nP -iTCP:"$PORT" -sTCP:LISTEN >/dev/null 2>&1; then
  echo "Port $PORT is already in use: an old $SERVER is probably still running."
  echo "Press Ctrl+C in its window, or run:  kill \$(lsof -t -iTCP:$PORT -sTCP:LISTEN)"
  exit 1
fi
mkdir -p runs
TUNNEL_LOG="runs/tunnel_way$1.log"

SERVER_PID=""
TUNNEL_PID=""
cleanup() {
  echo
  echo "Stopping server and tunnel..."
  [ -n "$TUNNEL_PID" ] && kill "$TUNNEL_PID" 2>/dev/null
  [ -n "$SERVER_PID" ] && kill "$SERVER_PID" 2>/dev/null
  wait 2>/dev/null
  exit 0
}
trap cleanup INT TERM

# 1) The server (its log lines show in this window)
echo "Starting $NAME on port $PORT ..."
"$PY" "$SERVER" &
SERVER_PID=$!
for _ in $(seq 1 40); do
  curl -s -o /dev/null "http://127.0.0.1:$PORT/" && break
  kill -0 "$SERVER_PID" 2>/dev/null || { echo "The server stopped while starting. See the error above."; exit 1; }
  sleep 0.5
done

# 2) The tunnel (http2, because QUIC is blocked on this network)
echo "Starting Cloudflare tunnel (log: $TUNNEL_LOG) ..."
cloudflared tunnel --protocol http2 --metrics "127.0.0.1:$METRICS" \
  --url "http://127.0.0.1:$PORT" >"$TUNNEL_LOG" 2>&1 &
TUNNEL_PID=$!
HOST=""
for _ in $(seq 1 60); do
  if [ "$(curl -s -o /dev/null -w '%{http_code}' "http://127.0.0.1:$METRICS/ready")" = "200" ]; then
    HOST=$(curl -s "http://127.0.0.1:$METRICS/quicktunnel" | sed -n 's/.*"hostname":"\([^"]*\)".*/\1/p')
    [ -n "$HOST" ] && break
  fi
  sleep 0.5
done
if [ -z "$HOST" ]; then
  echo "The tunnel did not connect within 30 s. Look at $TUNNEL_LOG, then try again."
  cleanup
fi

# 3) Wait until the public address works from the internet (DNS takes a few seconds)
echo "Tunnel up: $HOST  (waiting for it to be reachable ...)"
OK=""
for _ in $(seq 1 60); do
  if [ "$(curl -s -o /dev/null -w '%{http_code}' "https://$HOST/")" = "200" ]; then OK=1; break; fi
  sleep 0.5
done

URL="wss://$HOST"
printf '%s' "$URL" | pbcopy 2>/dev/null
echo
echo "=================================================================="
echo " $NAME is running"
[ -n "$OK" ] && echo " Reachable from the internet: yes" || echo " Not reachable yet; wait 30 s before registering it on the portal"
echo
echo " Portal endpoint (E2E and ASR):  $URL"
echo " (copied to the clipboard; choose \"My model hears the voice\")"
echo
echo " Test page on this Mac:  http://127.0.0.1:$PORT"
echo " Stop: Ctrl+C"
echo "=================================================================="
echo

# Keep running; if either part dies, say so and stop the other.
while kill -0 "$SERVER_PID" 2>/dev/null && kill -0 "$TUNNEL_PID" 2>/dev/null; do
  sleep 2
done
kill -0 "$SERVER_PID" 2>/dev/null || echo "The server stopped. See the error above."
kill -0 "$TUNNEL_PID" 2>/dev/null || echo "The tunnel stopped. See $TUNNEL_LOG."
cleanup
