#!/usr/bin/env bash
# End-to-end curl demo: reset -> supplement -> stale write -> withdraw.
set -euo pipefail

BASE_URL="${BASE_URL:-http://localhost:8000}"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "$TMP_DIR"' EXIT

say() { printf '\n\033[1;36m%s\033[0m\n' "$*"; }

json_version() {
  python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["version"])' "$1"
}

say "0. Reset demo data"
curl -fsS -X POST "$BASE_URL/api/admin/reset" > "$TMP_DIR/reset.json"
cat "$TMP_DIR/reset.json" | python3 -m json.tool | head -40

VERSION="$(curl -fsS "$BASE_URL/health" | python3 -c 'import json,sys; print(json.load(sys.stdin)["current_version"])')"
say "1. Current version: $VERSION"

say "2. Supplement seq=15: clean MILK at S1"
curl -fsS -X POST "$BASE_URL/api/acceptances" \
  -H 'Content-Type: application/json' \
  -d "{\"expected_version\":$VERSION,\"seq\":15,\"station_code\":\"S1\",\"cleared_allergens\":[\"MILK\"],\"note\":\"demo supplement\"}" \
  > "$TMP_DIR/supplement.json"
python3 - <<PY
import json
x=json.load(open("$TMP_DIR/supplement.json"))
print("new version:", x["version"])
print("affected:", x["affected_seqs"], "skipped processes:", x["skipped_process_seqs"])
print("resolved:", [(i["batch_no"], i["allergen_code"]) for i in x["resolved"]])
print("added:", [(i["batch_no"], i["allergen_code"]) for i in x["added"]])
print("current missing:", [(i["batch_no"], i["allergen_code"]) for i in x["missing_items"]])
PY

VERSION="$(json_version "$TMP_DIR/supplement.json")"
say "3. Stale write with expected_version=1 should return 409"
HTTP_CODE="$(curl -sS -o "$TMP_DIR/stale.json" -w '%{http_code}' \
  -X POST "$BASE_URL/api/acceptances" -H 'Content-Type: application/json' \
  -d '{"expected_version":1,"seq":16,"station_code":"S1","cleared_allergens":["MILK"]}')"
echo "HTTP $HTTP_CODE"
python3 -c 'import json; d=json.load(open("'"$TMP_DIR"'/stale.json"))["detail"]; print(d["error"], "current_version=", d["current_version"])'

say "4. Withdraw seq=15 with seen version $VERSION"
curl -fsS -X POST "$BASE_URL/api/acceptances/15/withdraw" \
  -H 'Content-Type: application/json' \
  -d "{\"expected_version\":$VERSION,\"reason\":\"demo withdraw\"}" \
  > "$TMP_DIR/withdraw.json"
python3 - <<PY
import json
x=json.load(open("$TMP_DIR/withdraw.json"))
print("new version:", x["version"])
print("affected:", x["affected_seqs"])
print("added back:", [(i["batch_no"], i["allergen_code"]) for i in x["added"]])
print("current missing:", [(i["batch_no"], i["allergen_code"]) for i in x["missing_items"]])
PY

say "Done. See requests.http for the full request set."
