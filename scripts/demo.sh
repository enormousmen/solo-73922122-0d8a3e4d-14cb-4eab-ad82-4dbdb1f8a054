#!/usr/bin/env bash
# End-to-end demo against a running tile-index service.
# Covers: publish/unpublish, paused merge, publishing DURING the merge,
# verifying unpublished tiles, and coverage-gated swaps (rejected on a gap,
# retried after filling it, and a two-phase swap with commit=false).
#
# Usage:  ./scripts/demo.sh [base_url]     (default http://localhost:8000)
set -euo pipefail

BASE="${1:-http://localhost:8000}"
pp() { python3 -m json.tool; }

echo "== 0. health =="
curl -s "$BASE/health" | pp

echo "== 1. publish batch 1 -> segment 1 =="
curl -s -X POST "$BASE/tiles/publish" -H 'content-type: application/json' -d '{
  "tiles": [
    {"z": 3, "x": 1, "y": 1, "summary": {"file": "3-1-1.pbf", "bytes": 14230, "sha256": "aaa"}},
    {"z": 3, "x": 2, "y": 2, "summary": {"file": "3-2-2.pbf", "bytes": 9812,  "sha256": "bbb"}}
  ]}' | pp

echo "== 2. publish batch 2 -> segment 2 (updates 3/1/1) =="
curl -s -X POST "$BASE/tiles/publish" -H 'content-type: application/json' -d '{
  "tiles": [
    {"z": 3, "x": 1, "y": 1, "summary": {"file": "3-1-1.pbf", "bytes": 15001, "sha256": "ccc"}}
  ]}' | pp

echo "== 3. query 3/1/1 (last operation wins) =="
curl -s "$BASE/tiles/3/1/1" | pp

echo "== 4. unpublish 3/2/2 -> segment 3 =="
curl -s -X POST "$BASE/tiles/unpublish" -H 'content-type: application/json' -d '{
  "tiles": [{"z": 3, "x": 2, "y": 2}],
  "reason": "stale source"}' | pp

echo "== 5. verify unpublished tile: GET 3/2/2 -> HTTP 404 =="
curl -s -w '\nHTTP %{http_code}\n' "$BASE/tiles/3/2/2"

echo "== 6. start a PAUSED merge of segments 2..3 =="
MERGE=$(curl -s -X POST "$BASE/merges" -H 'content-type: application/json' -d '{
  "first_segment_id": 2, "last_segment_id": 3, "pause_before_swap": true}')
echo "$MERGE" | pp
MERGE_ID=$(echo "$MERGE" | python3 -c 'import sys, json; print(json.load(sys.stdin)["id"])')

echo "== 7. DURING the paused merge: publish another batch (re-publishes 3/1/1) =="
curl -s -X POST "$BASE/tiles/publish" -H 'content-type: application/json' -d '{
  "tiles": [
    {"z": 3, "x": 1, "y": 1, "summary": {"file": "3-1-1.pbf", "bytes": 16600, "sha256": "ddd"}}
  ]}' | pp

echo "== 8. live segments are still unswapped while paused =="
curl -s "$BASE/segments" | pp

echo "== 9. commit the merge =="
curl -s -X POST "$BASE/merges/$MERGE_ID/commit" | pp

echo "== 10. after commit: the batch appended during the pause still wins =="
curl -s "$BASE/tiles/3/1/1" | pp

echo "== 11. unpublished 3/2/2 is still 404 (tombstone kept: segment 1 holds the tile) =="
curl -s -w '\nHTTP %{http_code}\n' "$BASE/tiles/3/2/2"

echo "== 12. live segments after the swap (replaced files reclaimed) =="
curl -s "$BASE/segments" | pp

# ---------------------------------------------------------------
# Coverage-gated tile swap (region 4/3/5, min zoom 4)
# ---------------------------------------------------------------

echo "== 13. swap REJECTED on a coverage gap (SE quarter 5/7/11 missing) =="
REJ=$(curl -s -w '\n%{http_code}' -X POST "$BASE/swaps" -H 'content-type: application/json' -d '{
  "region": {"z": 4, "x": 3, "y": 5},
  "min_zoom": 4,
  "publish": [
    {"z": 5, "x": 6, "y": 10, "summary": {"file": "5-6-10.pbf", "bytes": 8100}},
    {"z": 5, "x": 7, "y": 10, "summary": {"file": "5-7-10.pbf", "bytes": 9012}},
    {"z": 5, "x": 6, "y": 11, "summary": {"file": "5-6-11.pbf", "bytes": 8777}}
  ]}')
echo "$REJ" | head -n -1 | pp
echo "HTTP $(echo "$REJ" | tail -1)   (409 = rejected; body carries one uncovered z=30 cell)"
SWAP_ID=$(echo "$REJ" | head -n -1 | python3 -c 'import sys, json; print(json.load(sys.stdin)["swap_id"])')

echo "== 14. the rejected batch did NOT take effect (5/6/10 still 404) =="
curl -s -w '\nHTTP %{http_code}\n' "$BASE/tiles/5/6/10"

echo "== 15. normal publish fills the gap, then the swap commit succeeds =="
curl -s -X POST "$BASE/tiles/publish" -H 'content-type: application/json' -d '{
  "tiles": [{"z": 5, "x": 7, "y": 11, "summary": {"file": "5-7-11.pbf", "bytes": 8800}}]}' | pp
curl -s -X POST "$BASE/swaps/$SWAP_ID/commit" | pp

echo "== 16. the swap batch is now live (appended as one segment) =="
curl -s "$BASE/tiles/5/6/10" | pp
curl -s "$BASE/segments" | pp

echo "== 17. two-phase swap: register with commit=false, publish during the check =="
SWAP2=$(curl -s -X POST "$BASE/swaps" -H 'content-type: application/json' -d '{
  "region": {"z": 5, "x": 7, "y": 11},
  "min_zoom": 5,
  "commit": false,
  "publish": [{"z": 6, "x": 14, "y": 22, "summary": {"file": "6-14-22.pbf", "bytes": 4100}}],
  "unpublish": [{"z": 5, "x": 7, "y": 11}]}')
echo "$SWAP2" | pp
SWAP2_ID=$(echo "$SWAP2" | python3 -c 'import sys, json; print(json.load(sys.stdin)["id"])')
echo "-- precheck above says gap: batch unpublishes 5/7/11 and covers only one z=6 grandchild --"
echo "-- ordinary publish during the check window covers the other three --"
curl -s -X POST "$BASE/tiles/publish" -H 'content-type: application/json' -d '{
  "tiles": [
    {"z": 6, "x": 15, "y": 22, "summary": {"file": "6-15-22.pbf", "bytes": 3980}},
    {"z": 6, "x": 14, "y": 23, "summary": {"file": "6-14-23.pbf", "bytes": 4050}},
    {"z": 6, "x": 15, "y": 23, "summary": {"file": "6-15-23.pbf", "bytes": 4110}}
  ]}' | pp
echo "-- commit judges on the live tiles at commit time + the batch --"
curl -s -X POST "$BASE/swaps/$SWAP2_ID/commit" | pp

echo "== 18. after the swap: 5/7/11 unpublished, z=6 grandchildren live =="
curl -s -w '\nHTTP %{http_code}\n' "$BASE/tiles/5/7/11"
curl -s "$BASE/tiles/6/15/23" | pp
