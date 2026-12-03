#!/usr/bin/env bash
# End-to-end demo for the RAID4 block-disk service.
#
# Scenario A: concurrent writes to the two data slices of one stripe, both
#             must take effect and the XOR parity must stay consistent.
# Scenario B: crash AFTER the journal COMMIT (confirmed overwrite), then
#             restart with ANY one disk removed -> the overwrite survives,
#             the missing member is reconstructed via XOR.
# Scenario C: crash BEFORE COMMIT (unconfirmed overwrite), then restart with
#             a disk removed -> the whole tentative write is rolled back.
#
# Usage:
#   demo/demo.sh docker            # full flow via Docker Compose (default)
#   demo/demo.sh local             # full flow with a local Python interpreter
#   VICTIM=data0 demo/demo.sh ...  # restrict failure injection to one disk
set -euo pipefail

MODE="${1:-docker}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PORT="${PORT:-8000}"
BASE="http://127.0.0.1:${PORT}"
STRIPE="${STRIPE:-128}"
NUM_STRIPES="${NUM_STRIPES:-8}"
VICTIMS=(${VICTIM:-parity data0 data1})
LOCAL_PY="${LOCAL_PY:-${ROOT}/.venv/bin/python}"
[ -x "$LOCAL_PY" ] || LOCAL_PY="python3"
LOCAL_DATA="${DATA_DIR:-${ROOT}/demo/data-local}"
PID_FILE="${LOCAL_DATA}/service.pid"

c_green=$'\033[32m'; c_red=$'\033[31m'; c_yellow=$'\033[33m'; c_off=$'\033[0m'
say()  { printf '%s\n' "${c_yellow}== $* ==${c_off}"; }
pass() { printf '%s\n' "${c_green}[PASS]${c_off} $*"; }
fail() { printf '%s\n' "${c_red}[FAIL]${c_off} $*" >&2; exit 1; }

assert_eq() {
  local expected="$1" actual="$2" label="$3"
  if [ "$expected" != "$actual" ]; then
    fail "$label: expected <$expected> got <$actual>"
  fi
  pass "$label"
}

# ------------------------------------------------------------ service control
wait_healthy() {
  local deadline=$((SECONDS + 30))
  while (( SECONDS < deadline )); do
    if curl -fsS "$BASE/health" >/dev/null 2>&1; then return 0; fi
    sleep 0.3
  done
  fail "service did not become healthy on $BASE"
}

start_service() {
  say "start service ($MODE)"
  if [ "$MODE" = "docker" ]; then
    (cd "$ROOT" && docker compose up -d)
  else
    mkdir -p "$LOCAL_DATA"
    RAID4_DATA_DIR="$LOCAL_DATA" RAID4_STRIPE_SIZE="$STRIPE" \
    RAID4_NUM_STRIPES="$NUM_STRIPES" \
      nohup "$LOCAL_PY" -m uvicorn app.main:app \
        --host 127.0.0.1 --port "$PORT" \
        >"$LOCAL_DATA/service.log" 2>&1 &
    echo $! >"$PID_FILE"
  fi
  wait_healthy
}

stop_service() {
  say "stop service (simulated outage)"
  if [ "$MODE" = "docker" ]; then
    (cd "$ROOT" && docker compose stop)
  else
    [ -f "$PID_FILE" ] && kill "$(cat "$PID_FILE")" 2>/dev/null || true
    rm -f "$PID_FILE"
    # Wait until the port is really gone.
    for _ in $(seq 1 50); do
      curl -fsS "$BASE/health" >/dev/null 2>&1 || return 0
      sleep 0.2
    done
  fi
}

run_tool() {
  if [ "$MODE" = "docker" ]; then
    (cd "$ROOT" && docker compose run --rm raid4 "$@")
  else
    (cd "$ROOT" && "$LOCAL_PY" -I "$@")
  fi
}

disk_path() { # disk name -> image file name inside the data dir
  case "$1" in
    data0)  echo data0.img ;;
    data1)  echo data1.img ;;
    parity) echo parity.img ;;
    *) fail "unknown disk $1" ;;
  esac
}

remove_disk() {
  local img; img="$(disk_path "$1")"
  say "remove disk: $1 ($img)"
  if [ "$MODE" = "docker" ]; then
    (cd "$ROOT" && docker compose run --rm raid4 \
      python -c "import os; os.remove('/data/$img')")
  else
    rm -f "$LOCAL_DATA/$img"
  fi
}

rebuild_disk() {
  say "rebuild disk via XOR of the two survivors: $1"
  if [ "$MODE" = "docker" ]; then
    (cd "$ROOT" && docker compose run --rm raid4 \
      python tools/rebuild-disk.py "$1")
  else
    (cd "$ROOT" && "$LOCAL_PY" -I tools/rebuild-disk.py "$1" --data-dir "$LOCAL_DATA")
  fi
}

crash_inject() { # point offset payload
  if [ "$MODE" = "docker" ]; then
    set +e
    (cd "$ROOT" && docker compose run --rm raid4 \
      python tools/crash-inject.py --point "$1" --offset "$2" --data "$3")
    local rc=$?
    set -e
  else
    set +e
    (cd "$ROOT" && RAID4_DATA_DIR="$LOCAL_DATA" RAID4_STRIPE_SIZE="$STRIPE" \
      RAID4_NUM_STRIPES="$NUM_STRIPES" \
      "$LOCAL_PY" -I tools/crash-inject.py \
        --point "$1" --offset "$2" --data "$3" --data-dir "$LOCAL_DATA")
    local rc=$?
    set -e
  fi
  assert_eq "77" "$rc" "crash injection exit code (os._exit, no cleanup)"
}

# ----------------------------------------------------------------- API helpers
api_put() { # offset payload -> http status
  curl -sS -o /tmp/raid4-demo-put.out -w '%{http_code}' \
    -X PUT --data-binary "$2" "$BASE/blocks?offset=$1"
}
api_get() { # offset length [format] -> body
  curl -sS -H 'Accept: application/json' \
    "$BASE/blocks?offset=$1&length=$2&format=${3:-json}"
}
fixed24() { printf '%-24s' "$1"; }

# ==================================================================== Scenario
say "clean slate"
if [ "$MODE" = "docker" ]; then
  (cd "$ROOT" && docker compose down -v >/dev/null 2>&1 || true)
else
  rm -rf "$LOCAL_DATA"
fi

start_service
curl -fsS "$BASE/health" | python3 -m json.tool 2>/dev/null || true

# --------------------------------------------------------- A. concurrent write
say "Scenario A: concurrent writes to different data slices of stripe 0"
PAY_A="$(fixed24 'CONCURRENT-DATA0-AAAA')"
PAY_B="$(fixed24 'CONCURRENT-DATA1-BBBB')"
curl -sS -X PUT --data-binary "$PAY_A" "$BASE/blocks?offset=0" >/dev/null & p1=$!
curl -sS -X PUT --data-binary "$PAY_B" "$BASE/blocks?offset=$STRIPE" >/dev/null & p2=$!
# Wait for the two curls only; the service itself is also a background job.
wait "$p1" "$p2"
GOT_A="$(api_get 0 24 | python3 -c 'import sys,json;print(bytes.fromhex(json.load(sys.stdin)["hex"]).decode())')"
GOT_B="$(api_get "$STRIPE" 24 | python3 -c 'import sys,json;print(bytes.fromhex(json.load(sys.stdin)["hex"]).decode())')"
assert_eq "$PAY_A" "$GOT_A" "data0 slice keeps write A"
assert_eq "$PAY_B" "$GOT_B" "data1 slice keeps write B"
XOR_OK="$(curl -fsS "$BASE/stripes/0" | python3 -c 'import sys,json;print(json.load(sys.stdin)["xor_consistent"])')"
assert_eq "True" "$XOR_OK" "stripe 0 XOR identity holds after concurrent writes"

# --------------------------------------------- B. confirmed overwrite survives
BASELINE="$(fixed24 'BASELINE-DATA-0001')"
DURABLE="$(fixed24 'DURABLE-OVERWRITE-0002')"

for VICTIM in "${VICTIMS[@]}"; do
  say "Scenario B: confirmed overwrite, restart missing disk = $VICTIM"
  assert_eq "200" "$(api_put 0 "$BASELINE")" "seed committed baseline"
  assert_eq "$BASELINE" "$(api_get 0 24 | python3 -c 'import sys,json;print(bytes.fromhex(json.load(sys.stdin)["hex"]).decode())')" "baseline readable"

  stop_service
  crash_inject after_commit 0 "$DURABLE"
  remove_disk "$VICTIM"
  start_service

  MODE_NOW="$(curl -fsS "$BASE/health" | python3 -c 'import sys,json;print(json.load(sys.stdin)["mode"])')"
  assert_eq "degraded" "$MODE_NOW" "service runs degraded without $VICTIM"
  assert_eq "409" "$(api_put 0 'SHOULD-BE-REJECTED')" "writes rejected while a disk is missing"

  GOT="$(api_get 0 24 | python3 -c 'import sys,json;print(bytes.fromhex(json.load(sys.stdin)["hex"]).decode())')"
  assert_eq "$DURABLE" "$GOT" "confirmed overwrite survived crash + loss of $VICTIM"
  SRC="$(api_get 0 24 | python3 -c 'import sys,json;print(json.load(sys.stdin)["sources"][0]["source"])')"
  if [ "$VICTIM" = "data0" ]; then assert_eq "reconstructed" "$SRC" "data0 rebuilt from data1 XOR parity"; fi

  stop_service
  rebuild_disk "$VICTIM"
  start_service
  MODE_NOW="$(curl -fsS "$BASE/health" | python3 -c 'import sys,json;print(json.load(sys.stdin)["mode"])')"
  assert_eq "healthy" "$MODE_NOW" "service healthy after rebuilding $VICTIM"
  XOR_OK="$(curl -fsS "$BASE/stripes/0" | python3 -c 'import sys,json;print(json.load(sys.stdin)["xor_consistent"])')"
  assert_eq "True" "$XOR_OK" "XOR identity restored on stripe 0"
done

# ------------------------------------------- C. unconfirmed overwrite rolls back
TENTATIVE="$(fixed24 'TENTATIVE-ROLLBACK-003')"
for VICTIM in "${VICTIMS[@]}"; do
  say "Scenario C: unconfirmed overwrite rolled back, missing disk = $VICTIM"
  assert_eq "200" "$(api_put 0 "$BASELINE")" "seed committed baseline"
  stop_service
  crash_inject before_commit 0 "$TENTATIVE"
  remove_disk "$VICTIM"
  start_service

  GOT="$(api_get 0 24 | python3 -c 'import sys,json;print(bytes.fromhex(json.load(sys.stdin)["hex"]).decode())')"
  assert_eq "$BASELINE" "$GOT" "unconfirmed write rolled back despite missing $VICTIM"
  if [ "$MODE" = "local" ]; then
    if compgen -G "$LOCAL_DATA/journal-*.log" >/dev/null || [ -e "$LOCAL_DATA/journal.log" ]; then
      fail "journal files still present after rollback"
    else
      pass "journal discarded after rollback"
    fi
  fi

  stop_service
  rebuild_disk "$VICTIM"
  start_service
done

say "all scenarios completed successfully"
curl -fsS "$BASE/info" | python3 -m json.tool
if [ "$MODE" = "docker" ]; then
  say "service left running under Docker Compose; stop with: docker compose down"
else
  pass "demo finished; service still listening on $BASE (log: $LOCAL_DATA/service.log)"
fi
