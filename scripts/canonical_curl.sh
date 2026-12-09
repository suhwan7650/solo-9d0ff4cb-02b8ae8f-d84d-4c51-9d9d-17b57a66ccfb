#!/usr/bin/env bash
# Reproduce the task's canonical scenario against a running diagnostic API
# using curl + the report's beat buckets. Synchronization is poll-based (real
# timers, generous intervals) so the script is robust to scheduling stalls.
#
# Usage:
#   ./scripts/canonical_curl.sh                      # http://127.0.0.1:8080
#   BASE_URL=http://localhost:8080 ./scripts/canonical_curl.sh
#
# Start the service first, e.g.:  python3 -m service   or  docker compose up

set -euo pipefail

B="${BASE_URL:-http://127.0.0.1:8080}"
OLD_MS="${OLD_MS:-800}"
NEW_MS="${NEW_MS:-900}"

command -v curl >/dev/null || { echo "curl is required"; exit 2; }
command -v python3 >/dev/null || { echo "python3 is required"; exit 2; }

wait_gear_bucket() {
  # $1 = gear number, $2 = JSON list expected in the "pending" (or any) bucket
  local gear="$1" bucket="$2" expected="$3"
  local i
  for i in $(seq 1 200); do
    if curl -fsS "$B/api/report" \
        | GEAR="$gear" BUCKET="$bucket" EXPECTED="$expected" python3 -c '
import json, os, sys
r = json.load(sys.stdin)
g = next((x for x in r["gears"] if x["gear"] == int(os.environ["GEAR"])), None)
if g is None:
    sys.exit(1)
want = json.loads(os.environ["EXPECTED"])
sys.exit(0 if g[os.environ["BUCKET"]] == want else 1)'; then
      return 0
    fi
    sleep 0.02
  done
  echo "timeout waiting for gear $gear $bucket == $expected" >&2
  curl -s "$B/api/report" | python3 -m json.tool | head -80 >&2 || true
  return 1
}

post() {
  echo "+ POST $*"
  curl -fsS -X POST "$B$1" -H 'Content-Type: application/json' ${2:+-d "$2"}
  echo
}

echo "== target: $B  (old=${OLD_MS}ms new=${NEW_MS}ms) =="
curl -fsS --retry 30 --retry-connrefused --retry-delay 1 "$B/api/health" >/dev/null \
  || { echo "API not reachable at $B (start it with: python3 -m service / docker compose up)"; exit 2; }

post /api/sampling/start "{\"interval_ms\": $OLD_MS}"
wait_gear_bucket 1 sampled '[1]'
echo "== old gear beat 1 sampled; pausing =="
post /api/pause '{}'

wait_gear_bucket 1 pending '[2, 3]'
echo "== old gear backlog [2,3]; shifting to ${NEW_MS}ms =="
post /api/shift "{\"interval_ms\": $NEW_MS}"

wait_gear_bucket 2 pending '[1]'
echo "== new gear exactly one beat due; resuming =="
post /api/resume '{}'

sleep 0.1
echo "== final report (gears) =="
REPORT_FILE="$(mktemp)"
trap 'rm -f "$REPORT_FILE"' EXIT
curl -fsS "$B/api/report" > "$REPORT_FILE"
REPORT_FILE="$REPORT_FILE" python3 - <<'PY'
import json, os, sys

with open(os.environ["REPORT_FILE"], encoding="utf-8") as fh:
    r = json.load(fh)

ok = True
for g in r["gears"]:
    print('  gear #%s interval=%sms status=%s sampled=%s pending=%s missed=%s' % (
        g["gear"], g["interval_ms"], g["status"], g["sampled"], g["pending"], g["missed"]))

g1, g2 = r["gears"][0], r["gears"][1]
checks = [
    ("old missed == [2,3]", g1["missed"] == [2, 3]),
    ("old sampled == [1]",   g1["sampled"] == [1]),
    ("new sampled == [1]",   g2["sampled"] == [1]),
    ("new missed == []",     g2["missed"] == []),
]
for name, cond in checks:
    print(("PASS " if cond else "FAIL ") + name)
    ok = ok and cond
sys.exit(0 if ok else 1)
PY
echo "CANONICAL CURL SCENARIO: PASS"
