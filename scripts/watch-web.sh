#!/bin/sh
# Exit 1 when the shop does not answer. Point cron or an uptime check at this.
set -eu
url=${1:-http://127.0.0.1:8000/}
curl -fsS --max-time 10 "$url" >/dev/null
