#!/usr/bin/env bash
# Local smoke test without Docker: boots the WSGI app with a throwaway DB and
# exercises the full ledger + audit workflow over HTTP.
set -euo pipefail

PORT="${PORT:-8099}"
ROOT="$(cd "$(dirname "$0")" && pwd)"
TMP="$(mktemp -d)"
trap 'kill "${PID:-}" 2>/dev/null || true; rm -rf "$TMP"' EXIT

DATABASE_PATH="$TMP/smoke.sqlite3" SECRET_KEY=smoke \
  python3 -m gunicorn --bind "127.0.0.1:$PORT" --workers 1 wsgi:app \
  >"$TMP/server.log" 2>&1 &
PID=$!

for _ in $(seq 1 40); do
  if curl -fsS "http://127.0.0.1:$PORT/healthz" >/dev/null 2>&1; then break; fi
  sleep 0.25
done

BASE="http://127.0.0.1:$PORT"
JAR="$TMP/cookies.txt"
pass() { printf 'ok   %s\n' "$1"; }
fail() { printf 'FAIL %s\n' "$1"; exit 1; }

[ "$(curl -sS -o /dev/null -w '%{http_code}' "$BASE/healthz")" = 200 ] \
  && pass "healthz" || fail "healthz"

[ "$(curl -sS -o /dev/null -w '%{http_code}' "$BASE/")" = 200 ] \
  && pass "ledger page" || fail "ledger page"
[ "$(curl -sS -o /dev/null -w '%{http_code}' "$BASE/audit")" = 200 ] \
  && pass "audit page" || fail "audit page"

# POST without a CSRF token must be refused.
curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/nocsrf.html" \
  "$BASE/batches" -d 'store=X&amount=1'
grep -q "表单已过期" "$TMP/nocsrf.html" && pass "csrf rejection" || fail "csrf rejection"

token() { curl -sS -c "$JAR" -b "$JAR" "$BASE/" | sed -n 's/.*name="csrf_token" value="\([^"]*\)".*/\1/p' | head -1; }
T="$(token)"
[ -n "$T" ] && pass "csrf token issued" || fail "csrf token"

# Batch 1: opening→day one movement on S001/S002.
curl -sS -c "$JAR" -b "$JAR" -o /dev/null "$BASE/batches" \
  --data-urlencode "csrf_token=$T" \
  -d 'store=S001&amount=1200&store=S002&amount=-300&biz_date=2026-11-27&note=day1'
curl -sS -c "$JAR" -b "$JAR" -o /dev/null "$BASE/batches/1/commit" \
  --data-urlencode "csrf_token=$T"
pass "batch 1 posted"

# Batch 2: S001 top-up.
curl -sS -c "$JAR" -b "$JAR" -o /dev/null "$BASE/batches" \
  --data-urlencode "csrf_token=$T" -d 'store=S001&amount=300&note=topup'
curl -sS -c "$JAR" -b "$JAR" -o /dev/null "$BASE/batches/2/commit" \
  --data-urlencode "csrf_token=$T"
pass "batch 2 posted"

curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/full.html" "$BASE/audit" \
  -F "csrf_token=$T" -F "report=@$ROOT/sample_data/report_export.csv"
grep -q "可以拼出完整导出" "$TMP/full.html" && pass "full export recognized" \
  || fail "full export"

curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/break.html" "$BASE/audit" \
  -F "csrf_token=$T" -F "report=@$ROOT/sample_data/report_break.csv"
grep -q "最早接不上的页" "$TMP/break.html" && pass "break page reported" \
  || fail "break page"

# A staged (补账中) batch must not affect the audit.
curl -sS -c "$JAR" -b "$JAR" -o /dev/null "$BASE/batches" \
  --data-urlencode "csrf_token=$T" -d 'store=S009&amount=77&note=staged'
curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/staged.html" "$BASE/audit" \
  -F "csrf_token=$T" -F "report=@$ROOT/sample_data/report_export.csv"
grep -q "处于补账中" "$TMP/staged.html" && grep -q "可以拼出完整导出" "$TMP/staged.html" \
  && pass "audit ignores staged batch" || fail "staged batch isolation"

# Second staged batch is rejected (one open supplementary batch at a time).
curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/conflict.html" \
  "$BASE/batches" --data-urlencode "csrf_token=$T" -d 'store=S009&amount=1' 
grep -q "处于“补账中”" "$TMP/conflict.html" && pass "concurrent staged batch rejected" \
  || fail "staged conflict"

# Invalid amount is rejected with a readable message.
curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/bad.html" "$BASE/audit" \
  -F "csrf_token=$T" -F "report=@$ROOT/sample_data/report_bad_amount.csv"
grep -q "整数分" "$TMP/bad.html" && pass "non-integer amount rejected" \
  || fail "bad amount"

# JSON export is downloadable.
curl -sS -c "$JAR" -b "$JAR" -o "$TMP/run.json" "$BASE/audit/1/export.json"
python3 -c "import json,sys; d=json.load(open('$TMP/run.json')); assert d['full_export'] is True" \
  && pass "json export" || fail "json export"

# Run 1 predates any handover: JSON marks it as zero-opening.
python3 -c "import json; d=json.load(open('$TMP/run.json')); o=d['opening']; assert o['zero_opening'] is True and o['version'] is None" \
  && pass "pre-handover run marked zero opening" || fail "zero opening marker"

# ---------------------------------------------------------------- handover
# A staged batch (#3, S009) is still 补账中: derivation must ignore it and the
# handover must not disturb supplementary entry or audits.

# Mismatched pair: rejected, discrepancy listed, original (zero) opening kept.
curl -sS -c "$JAR" -b "$JAR" -o "$TMP/mismatch.html" "$BASE/handover" \
  -F "csrf_token=$T" -F "seq_a=1" -F "seq_b=2" \
  -F "table_a=@$ROOT/sample_data/handover_first.csv" \
  -F "table_b=@$ROOT/sample_data/handover_mismatch.csv"
grep -q "推算不一致" "$TMP/mismatch.html" && grep -q "S003" "$TMP/mismatch.html" \
  && grep -q "零期初" "$TMP/mismatch.html" \
  && pass "handover mismatch listed, opening unchanged" || fail "handover mismatch"

# Consistent pair: opening version #1 approved and enabled.
curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/handover.html" "$BASE/handover" \
  -F "csrf_token=$T" -F "seq_a=1" -F "seq_b=2" \
  -F "table_a=@$ROOT/sample_data/handover_first.csv" \
  -F "table_b=@$ROOT/sample_data/handover_second.csv"
grep -q "期初版本 #1 已启用" "$TMP/handover.html" && pass "handover approved" \
  || fail "handover approve"

# Audit against the new opening: page shows batch-2 balances incl. opening.
curl -sS -c "$JAR" -b "$JAR" -L -o "$TMP/opened.html" "$BASE/audit" \
  -F "csrf_token=$T" -F "report=@$ROOT/sample_data/report_after_handover.csv"
grep -q "可以拼出完整导出" "$TMP/opened.html" && grep -q "交割批号 1 → 2" "$TMP/opened.html" \
  && pass "audit uses approved opening" || fail "audit with opening"

# That run's JSON notes the opening version and both handover batches.
curl -sS -c "$JAR" -b "$JAR" -o "$TMP/run4.json" "$BASE/audit/4/export.json"
python3 -c "import json; d=json.load(open('$TMP/run4.json')); o=d['opening']; assert o['version']==1 and o['seq_a']==1 and o['seq_b']==2 and o['zero_opening'] is False" \
  && pass "json notes opening version and handover batches" || fail "json opening"

echo "all smoke checks passed"
