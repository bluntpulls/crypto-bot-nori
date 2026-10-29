#!/bin/bash
# Keep a Cloudflare quick tunnel alive and sync MINIAPP_URL into .env
set -euo pipefail
ROOT="/Users/bluntpulls/bots crypto"
ENV_FILE="$ROOT/.env"
LOG="/tmp/norix_cf.log"
URL_FILE="/tmp/norix_miniapp_url"

pkill -f "cloudflared tunnel --url http://127.0.0.1:8000" 2>/dev/null || true
sleep 1
: > "$LOG"

# Ensure API is up
if ! curl -sS -o /dev/null -w '' --connect-timeout 2 http://127.0.0.1:8000/docs; then
  echo "API not reachable on :8000" >&2
fi

/opt/homebrew/bin/cloudflared tunnel --url http://127.0.0.1:8000 --protocol http2 >>"$LOG" 2>&1 &
CF_PID=$!

url=""
for i in $(seq 1 30); do
  sleep 2
  url=$(grep -Eo 'https://[a-z0-9-]+\.trycloudflare\.com' "$LOG" | tail -1 || true)
  if [ -n "$url" ]; then
    # Prefer a real HTTP response (200/30x/404 ok; 530/000 not)
    code=$(curl -sS -o /dev/null -w '%{http_code}' --connect-timeout 8 "$url/docs" || echo 000)
    echo "try=$i url=$url code=$code" >>"$LOG"
    if [ "$code" = "200" ] || [ "$code" = "404" ] || [ "$code" = "307" ] || [ "$code" = "302" ]; then
      break
    fi
    # Also accept miniapp path
    code2=$(curl -sS -o /dev/null -w '%{http_code}' --connect-timeout 8 "$url/miniapp/" || echo 000)
    echo "try=$i miniapp code=$code2" >>"$LOG"
    if [ "$code2" = "200" ]; then
      break
    fi
    url=""
  fi
done

if [ -z "$url" ]; then
  echo "Failed to establish trycloudflare URL" >&2
  wait $CF_PID
  exit 1
fi

mini="$url/miniapp/"
echo -n "$mini" > "$URL_FILE"
python3 - <<PY
from pathlib import Path
import re
p = Path("$ENV_FILE")
text = p.read_text()
url = "$mini"
if re.search(r"(?m)^MINIAPP_URL=", text):
    text = re.sub(r"(?m)^MINIAPP_URL=.*$", f"MINIAPP_URL={url}", text)
else:
    text += f"\nMINIAPP_URL={url}\n"
p.write_text(text)
print("MINIAPP_URL updated")
PY

# Reload bot so MenuButtonWebApp + keyboards pick up new URL
launchctl kickstart -k "gui/$(id -u)/com.norix.bot" 2>/dev/null || true

# Keep cloudflared in foreground of this wrapper (LaunchAgent KeepAlive)
wait $CF_PID
