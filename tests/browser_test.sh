#!/bin/sh
# Headless-Chrome integration tests for the html-review overlay.
# Fixture pages under tests/browser/ drive the overlay themselves and report
# PASS/FAIL lines through comment threads; this script orchestrates servers,
# Chrome, and the file mutations between reloads, then checks the reports.
# Skips (exit 0) when Chrome isn't available. Opt in via:  BROWSER=1 tests/run.sh
set -u

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
CHROME="${CHROME:-/Applications/Google Chrome.app/Contents/MacOS/Google Chrome}"
if [ ! -x "$CHROME" ]; then
  CHROME="$(command -v google-chrome || command -v chromium || true)"
fi
if [ -z "${CHROME:-}" ] || [ ! -x "$CHROME" ]; then
  echo "SKIP  browser tests: no Chrome/Chromium found (set CHROME=...)"
  exit 0
fi

FAILED=0
note() { echo "$@"; }

serve() { # $1=docdir -> sets STATE, BASE, TOKEN, SRVPID
  STATE="$(mktemp -d)"
  python3 "$ROOT/server.py" serve --file "$1/index.html" --state "$STATE" >/dev/null 2>&1 &
  SRVPID=$!
  URL="$(python3 "$ROOT/server.py" url --state "$STATE")" || { echo "FAIL  server start"; exit 1; }
  BASE="${URL%/?t=*}"
  TOKEN="${URL#*t=}"
}

chrome_bg() { # $1=url -> sets CHRPID
  "$CHROME" --headless=new --disable-gpu --user-data-dir="$(mktemp -d)" "$1" >/dev/null 2>&1 &
  CHRPID=$!
}

reports() { # $1=state $2=prefix
  python3 - "$1" "$2" <<'EOF'
import json, sys
th = json.load(open(sys.argv[1] + "/threads.json"))
for t in th["threads"]:
    for m in t["messages"]:
        if m["text"].startswith(sys.argv[2]):
            print(m["text"])
EOF
}

teardown() {
  kill "${CHRPID:-0}" 2>/dev/null
  kill "${SRVPID:-0}" 2>/dev/null
  wait "${CHRPID:-0}" "${SRVPID:-0}" 2>/dev/null || true
  rm -rf "${STATE:-}" "${DOCS:-}"
}

# ---------- suite 1: sibling capture / offsets / inflight / ack ----------
DOCS="$(mktemp -d)"
printf '<html><body><h1>main</h1><a href="autotest.html">t</a></body></html>\n' > "$DOCS/index.html"
cp "$ROOT/tests/browser/autotest.html" "$DOCS/autotest.html"
serve "$DOCS"
chrome_bg "$BASE/autotest.html?t=$TOKEN"
sleep 15
OUT="$(reports "$STATE" AUTOTEST)"
echo "$OUT" | grep -q "PASS" || { echo "FAIL  autotest produced no report"; FAILED=1; }
echo "$OUT" | sed 1d
echo "$OUT" | grep -q "FAIL" && FAILED=1
teardown

# ---------- suite 2: duplicate re-anchoring across reloads ----------
DOCS="$(mktemp -d)"
printf '<html><body><h1>t</h1><a href="dup.html">d</a></body></html>\n' > "$DOCS/index.html"
cp "$ROOT/tests/browser/dup.html" "$DOCS/dup.html"
serve "$DOCS"
chrome_bg "$BASE/dup.html?t=$TOKEN"
sleep 6
# phase 2: shift offsets ahead of the duplicates -> reload, must re-anchor to
# the same (middle) occurrence with freshly stamped offsets
python3 - "$DOCS/dup.html" <<'EOF'
import sys
p = sys.argv[1]
t = open(p).read()
open(p, "w").write(t.replace("<body>", "<body><!-- shift offsets -->", 1))
EOF
sleep 6
# phase 3: delete the first duplicate -> ambiguous, must read as lost
python3 - "$DOCS/dup.html" <<'EOF'
import sys
p = sys.argv[1]
t = open(p).read()
open(p, "w").write(t.replace("<p>dup line here</p>\n", "", 1))
EOF
sleep 6
EXPECT2="$(python3 - "$DOCS/dup.html" <<'EOF'
import re, sys
# reconstruct the phase-2 file (first duplicate restored) and report the
# code-point offset of the MIDDLE occurrence
t = open(sys.argv[1]).read()
t = t.replace("<p>dup line here</p>", "<p>dup line here</p>\n<p>dup line here</p>", 1)
print([m.start() for m in re.finditer("dup line here", t)][1])
EOF
)"
OUT="$(reports "$STATE" GEN)"
echo "$OUT"
echo "$OUT" | grep -q "GEN1 occ=1 " || { echo "FAIL  gen1 should record middle occurrence"; FAILED=1; }
echo "$OUT" | grep -q "GEN2 start=$EXPECT2 lost=false markers=1" || { echo "FAIL  gen2 should re-anchor to the middle occurrence (start=$EXPECT2)"; FAILED=1; }
echo "$OUT" | grep -q "GEN3 .*lost=true markers=0" || { echo "FAIL  gen3 should read as lost, not silently re-anchor"; FAILED=1; }
teardown

# ---------- suite 3: thread cards must not follow a shifted selector ----------
DOCS="$(mktemp -d)"
printf '<html><body><h1>t</h1><a href="shift.html">s</a></body></html>\n' > "$DOCS/index.html"
cp "$ROOT/tests/browser/shift.html" "$DOCS/shift.html"
serve "$DOCS"
chrome_bg "$BASE/shift.html?t=$TOKEN"
sleep 8
# delete the first heading -> :nth-of-type(2) now matches "Charlie section"
python3 - "$DOCS/shift.html" <<'EOF'
import sys
p = sys.argv[1]
t = open(p).read()
open(p, "w").write(t.replace("<h2>Alpha section</h2>\n", "", 1))
EOF
sleep 8
OUT="$(reports "$STATE" SHIFT)"
echo "$OUT"
echo "$OUT" | grep -q "SHIFT1 boxes=1" || { echo "FAIL  shift1 should anchor the card to Bravo"; FAILED=1; }
echo "$OUT" | grep -q "SHIFT2 boxes=0 card=true lost=true" || { echo "FAIL  shift2 card should read as unanchored, not follow the selector to Charlie"; FAILED=1; }
teardown

# ---------- suite 4: finishing lifecycle, resolve/reopen, ready beacon ----------
DOCS="$(mktemp -d)"
printf '<html><body><h1>t</h1><a href="finish.html">f</a></body></html>\n' > "$DOCS/index.html"
cp "$ROOT/tests/browser/finish.html" "$DOCS/finish.html"
serve "$DOCS"
chrome_bg "$BASE/finish.html?t=$TOKEN"
sleep 16
OUT="$(reports "$STATE" FINISH; reports "$STATE" ENDED)"
echo "$OUT"
echo "$OUT" | grep -q "FINISH ready=true" || { echo "FAIL  overlay never sent the ready beacon"; FAILED=1; }
echo "$OUT" | grep -q "card=1 afterResolve=0 head=true" || { echo "FAIL  resolve should move the card into the resolved section"; FAILED=1; }
echo "$OUT" | grep -q "afterReopen=1" || { echo "FAIL  reopen should put the card back in the margin"; FAILED=1; }
echo "$OUT" | grep -q "finishing=true toolsOff=true submitOff=true" || { echo "FAIL  Finish should open the finishing phase and close the tools"; FAILED=1; }
echo "$OUT" | grep -q "status=finishing" || { echo "FAIL  Finish must not end the review outright"; FAILED=1; }
echo "$OUT" | grep -q "ENDED true" || { echo "FAIL  End now should report the abandoned work"; FAILED=1; }
teardown

[ "$FAILED" -eq 0 ] && echo "browser tests: OK" || echo "browser tests: FAILED"
exit "$FAILED"
