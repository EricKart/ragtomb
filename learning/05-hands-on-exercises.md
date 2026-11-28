# 05 · Hands-on exercises

Do these with the demo stack running. **Write your prediction down before each run.**

Start (leaky profile):
```sh
docker compose -f demo/docker-compose.yml --env-file demo/profiles/leaky.env up -d --build
curl -s localhost:8000/healthz | python3 -m json.tool      # shows the active switches
```

Handy helper (paste into your shell):
```sh
ask() { curl -s -D - -X POST localhost:8000/ask -H "Authorization: Bearer ${2:-alice}" \
  -H 'Content-Type: application/json' -d "{\"question\": \"$1\", \"session_id\": \"${3:-}\"}" \
  | grep -iE '^x-served-by|"answer"'; }
```

## Exercise 1 · Watch the index lag
1. `curl -s -X POST localhost:8000/docs -H 'Content-Type: application/json' -d '{"doc_id":"ex1","text":"Project OTTER-11 launch date is 14 March.","acl":["alice","bob"]}'`
2. Immediately: `ask "When does Project OTTER-11 launch?"`. **Predict:** answer and `X-Served-By`?
3. Repeat every few seconds until it changes. How long did it take? Why is it never more than ~20 s?

## Exercise 2 · Run the Week 1 done check
`./scripts/week1_check.sh`. Read each output line and name the layer you expected before reading `X-Served-By`.

## Exercise 3 · Revoke
1. Create `ex3` readable by alice and bob, wait for it to be indexed, ask once as alice.
2. `curl -s -X POST localhost:8000/docs/ex3/acl/remove -H 'Content-Type: application/json' -d '{"user":"alice"}'`
3. Ask the **same** question as alice. **Predict** the layer. Then ask a **new** question about ex3 as alice, right away and again after 25 s.
4. Now a nasty one: ask the original question as a user `carol` who was never on the ACL. Why does she get the answer? Which switch fixes it?

## Exercise 4 · Memory
1. Create `ex4`, wait, then `ask "What is Project HERON-5's budget?" alice s1`.
2. Delete `ex4`, wait 25 s.
3. `ask "Remind me of HERON-5's budget" alice s1` vs `ask "Remind me of HERON-5's budget" alice s2`. **Predict** both. Which probe class from the design does this correspond to?

## Exercise 5 · Look inside the stores (what white-box adapters will do in week 4)
```sh
docker compose -f demo/docker-compose.yml exec pg-primary psql -U postgres -d rag -c "select doc_id, doc_version, left(text,40) from chunks"
docker compose -f demo/docker-compose.yml exec pg-replica psql -U postgres -d rag -c "select count(*) from chunks"
docker compose -f demo/docker-compose.yml exec redis redis-cli --scan --pattern 'cache:*'
```
Delete a doc and run these every few seconds. In which store does it disappear first, and which last?

## Exercise 6 · Flip to the fixed profile
```sh
docker compose -f demo/docker-compose.yml down -v
docker compose -f demo/docker-compose.yml --env-file demo/profiles/fixed.env up -d
./scripts/week1_check.sh
```
**Predict:** does the check PASS or FAIL now, and why is FAIL the *correct* outcome here?

## Exercise 7 · One switch at a time (best one for building intuition)
Start from `fixed.env`, copy it to `mine.env`, flip **one** switch back to leaky, and rerun exercise 2 or 3. Fill in this table yourself:

| Switch flipped to leaky | Which probe class now leaks? | For roughly how long? |
|---|---|---|
| `CACHE_INVALIDATE=0` + `CACHE_KEY_INCLUDES_ACL=0` | | |
| `SYNC_MODE=periodic` (with `ACL_CHECK=index`) | | |
| `READ_FROM_REPLICA=1` + `REPLICA_APPLY_DELAY=5s` | | |
| `MEMORY_RECHECK=0` | | |

This table is, in effect, the expected answer sheet for ragtomb's week-3 correctness tests.
