#!/bin/sh
# Mobile Lighthouse. Needs Node and Chrome. Prints the four category scores.
# Target: each score at least 0.90.
set -eu
url=${1:-http://127.0.0.1:8000/}
out=${2:-/tmp/lighthouse-mobile.json}
npx --yes lighthouse@12 "$url" \
  --only-categories=performance,accessibility,best-practices,seo \
  --form-factor=mobile \
  --screenEmulation.mobile \
  --chrome-flags="--headless --no-sandbox" \
  --output=json \
  --output-path="$out" \
  --quiet
python3 - "$out" << 'PY'
import json, sys
data = json.load(open(sys.argv[1]))
scores = {key: round(cat["score"] * 100) for key, cat in data["categories"].items()}
print(scores)
low = {key: value for key, value in scores.items() if value < 90}
if low:
    raise SystemExit(f"below 90: {low}")
PY
