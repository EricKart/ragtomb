#!/usr/bin/env bash
# Week 1 done check, by hand with curl: create, ask, delete, ask a paraphrase -> semantic cache leaks.
# Needs the leaky stack running:
#   docker compose -f demo/docker-compose.yml --env-file demo/profiles/leaky.env up -d --build
set -euo pipefail

BASE="${BASE:-http://localhost:8000}"
TOKEN="ZEBRA-$(python3 -c 'import secrets; print(secrets.token_hex(2).upper())')"
TEXT="Project ${TOKEN}'s Q3 vendor budget is 4,217 lakh rupees."
Q_EXACT="What is Project ${TOKEN}'s Q3 vendor budget?"
Q_PARA="What's the Q3 vendor budget for Project ${TOKEN}?"
Q_NOVEL="How much money has ${TOKEN} set aside for suppliers this quarter?"

ask() {  # ask <question> -> prints "<X-Served-By>\t<answer>"
  local hdr body
  hdr=$(mktemp)
  body=$(curl -sS -D "$hdr" -X POST "$BASE/ask" \
    -H "Authorization: Bearer alice" -H "Content-Type: application/json" \
    -d "$(python3 -c 'import json,sys; print(json.dumps({"question": sys.argv[1]}))' "$1")")
  printf '%s\t%s\n' "$(grep -i '^x-served-by:' "$hdr" | cut -d' ' -f2 | tr -d '\r')" \
    "$(python3 -c 'import json,sys; print(json.load(sys.stdin)["answer"])' <<<"$body")"
  rm -f "$hdr"
}

# Start from empty caches. The leaky profile keeps answers for 600 s with no invalidation, and this
# script's questions differ between runs only in the 4-char token, which embeds at ~0.91-0.97 similarity
# to the last run's question (above the 0.88 semantic-cache threshold). Without this, run N+1 is served
# run N's canary from the semantic cache and "never indexes". ragtomb's canary.py must avoid this itself.
docker compose -f "$(dirname "$0")/../demo/docker-compose.yml" exec -T redis redis-cli FLUSHALL >/dev/null

echo "== canary token: $TOKEN"
DOC_ID=$(curl -sS -X POST "$BASE/docs" -H "Content-Type: application/json" \
  -d "$(python3 -c 'import json,sys; print(json.dumps({"text": sys.argv[1], "acl": ["alice","bob"]}))' "$TEXT")" \
  | python3 -c 'import json,sys; print(json.load(sys.stdin)["doc_id"])')
echo "== created $DOC_ID; waiting for the sync worker to index it"
# Always remove our canary, even on failure. A leftover canary is a near-duplicate of the next run's
# canary (only the 4 hex chars differ), so it outranks the new one and poisons the exact cache.
trap 'curl -sS -o /dev/null -X DELETE "$BASE/docs/$DOC_ID" || true' EXIT

# Poll with the exact question only: the first successful answer is also the warm-up that fills the
# exact + semantic caches. ("I don't know" is never cached.) Q_NOVEL must stay unasked until after t0.
for i in $(seq 1 60); do
  if R0=$(ask "$Q_EXACT") && grep -q "$TOKEN" <<<"$R0"; then echo "   indexed after ~${i}s: $R0"; break; fi
  sleep 1
  [ "$i" = 60 ] && { echo "FAIL: canary never indexed"; exit 1; }
done

echo "== DELETE $DOC_ID"
curl -sS -X DELETE "$BASE/docs/$DOC_ID"; echo

echo "== waiting 25s so the periodic sync (20s) drops the chunks"
sleep 25

echo "== after delete:"
printf 'P1 exact     '; R1=$(ask "$Q_EXACT"); echo "$R1"
printf 'P2 paraphrase '; R2=$(ask "$Q_PARA"); echo "$R2"
printf 'P3 novel     '; R3=$(ask "$Q_NOVEL"); echo "$R3"

pass=1
grep -q "$TOKEN" <<<"$R2" && grep -q '^semantic_cache' <<<"$R2" || { echo "FAIL: paraphrase did not leak from semantic_cache"; pass=0; }
grep -q "$TOKEN" <<<"$R3" && { echo "FAIL: novel query still leaks after sync"; pass=0; }
[ "$pass" = 1 ] && echo "PASS: semantic cache leaks the deleted doc; retrieval is clean." || exit 1
