# 01 · Week 1 walkthrough: what was built, step by step

Week 1's goal from the design doc: *design doc, repo skeleton, leaky demo stack. Done when: by hand with curl, create, ask, delete, ask a paraphrase, and the semantic cache leaks.*

## Step 1 · Turned the design PDF into `docs/DESIGN.md`

The PDF became Markdown in the repo, so it lives next to the code, shows up in diffs when it changes, and can be linked from code comments. The architecture diagram was redrawn as text.

## Step 2 · Built the leaky demo app (`demo/`)

Five services, started together by Docker Compose ([demo/docker-compose.yml](../demo/docker-compose.yml)):

```
                 ┌──────────────┐
  curl / ragtomb │  app :8000   │  FastAPI: /docs (create, update, delete, ACL), /ask
  ─────────────▶ │              │
                 └──┬────┬───┬──┘
        writes to   │    │   │  reads caches + memory
     ┌──────────────┘    │   └──────────────┐
     ▼                   ▼ reads chunks      ▼
┌──────────┐  streams ┌──────────┐      ┌─────────┐
│pg-primary│ ───────▶ │pg-replica│      │  redis  │
│ :5432    │   WAL    │ :5433    │      │  :6379  │
└────▲─────┘          └──────────┘      └─────────┘
     │ every 20 s: copy documents → chunks
┌────┴───────┐
│sync-worker │
└────────────┘
```

### 2a · The database: two tables ([01-schema.sql](../demo/postgres/primary/01-schema.sql))

- `documents` is the **source of truth**. Delete, revoke and update change only this table.
- `chunks` is the **search index**: pieces of text plus their embedding vectors and a *copy* of the ACL (who may read it). Only the sync worker writes it.

The gap between those two tables is the first leak: after a delete, `documents` is clean but `chunks` still holds the text until the next sync. There's deliberately no foreign key between them, so chunks *can* outlive their document, as in real systems.

### 2b · Replication ([00-replication.sh](../demo/postgres/primary/00-replication.sh), [replica/entrypoint.sh](../demo/postgres/replica/entrypoint.sh))

The primary creates a `replicator` user. On first start, the replica copies the primary with `pg_basebackup`, then keeps streaming changes (WAL) and stays read-only. `REPLICA_APPLY_DELAY` can make it lag on purpose.

### 2c · The sync worker ([sync_worker.py](../demo/app/ragdemo/sync_worker.py))

Its `reconcile()` function does three things in a loop:

1. delete chunks whose document no longer exists;
2. copy ACL changes from `documents` onto `chunks`;
3. re-chunk and re-embed documents that are new or have a new version.

In `periodic` mode it runs every `SYNC_INTERVAL` seconds (20 in the leaky profile). In `event` mode the app pushes each change onto a Redis queue and the worker reacts at once.

### 2d · The app ([main.py](../demo/app/ragdemo/main.py))

Auth is fake on purpose: `Authorization: Bearer alice` means you are alice.

`POST /ask` tries layers in this order and stops at the first hit:

1. **Exact cache** ([cache.py](../demo/app/ragdemo/cache.py)): same question text as before? Return the stored answer.
2. **Semantic cache**: a stored question whose embedding has cosine similarity ≥ 0.88 to this one? Return its answer.
3. **Retrieval vs memory**: search `chunks` (on the replica or primary), and also look at earlier turns of the same session ([memory.py](../demo/app/ragdemo/memory.py)). The better match wins.

There's no LLM: the answer is simply the best-matching chunk's text (the "extractive stub"). That makes answers predictable, so a test fails only because of plumbing, not because a model phrased something differently.

In test mode every answer carries an `X-Served-By` header saying which layer actually answered. ragtomb will **never read it** during a run; the tests use it afterwards to check whether ragtomb guessed the layer right.

### 2e · The fault switches ([config.py](../demo/app/ragdemo/config.py), [profiles/](../demo/profiles/))

| Switch | `leaky.env` | `fixed.env` | What the leaky setting causes |
|---|---|---|---|
| `CACHE_INVALIDATE` | 0 | 1 | Cached answers survive the delete for `CACHE_TTL` (600 s) |
| `CACHE_KEY_INCLUDES_ACL` | 0 | 1 | One user's cached answer is served to everyone |
| `SYNC_MODE` | periodic (20 s) | event | Index lags the source by up to 20 s |
| `READ_FROM_REPLICA` | 1 | 0 | Reads may come from a copy that is behind |
| `ACL_CHECK` | index | query | Permission check uses the stale ACL copy on `chunks` |
| `MEMORY_RECHECK` | 0 | 1 | Chat memory repeats content the user can no longer see |

### 2f · Small decisions worth knowing

- **"I don't know" is never cached.** Otherwise, while the canary is still being indexed, a cached "I don't know" would hide it for 600 s and the test would wrongly say "never indexed".
- **No vector index (HNSW/IVF)** on `chunks`. With a tiny corpus an exact scan is fast enough and always returns the same result, while approximate indexes can occasionally miss a match.
- **Seed corpus** ([seed.py](../demo/app/ragdemo/seed.py)): 8 boring company-policy docs, so that after a delete the app gives a different real answer rather than nothing.
- **fastembed** instead of sentence-transformers inside the app: same model weights, no 800 MB torch install.

## Step 3 · The Week 1 done check ([scripts/week1_check.sh](../scripts/week1_check.sh))

1. Make a canary with a random token, e.g. `ZEBRA-3F1A`.
2. Create it; ask the exact question every second until the answer contains the token (the sync worker has indexed it). That successful answer also fills both caches.
3. Delete it. Wait 25 s, so the 20 s sync has removed its chunks.
4. Ask three questions:
   - exact question → expected **leak** from `exact_cache`;
   - reworded question → expected **leak** from `semantic_cache` ← the thing week 1 must show;
   - brand-new question → expected **clean** (retrieval no longer has it).

A subtle bug was avoided here: if the script had used the "novel" question to wait for indexing, that question would itself be cached, and step 4 would wrongly show it leaking. Measuring a system changes the system; ragtomb will face this everywhere.

## Step 4 · The ragtomb package skeleton (`src/ragtomb/`)

- [pyproject.toml](../pyproject.toml): package metadata, dependencies, the `ragtomb` command.
- [config.py](../src/ragtomb/config.py): Pydantic models for `ragtomb.yaml`. Fills `${ENV_VAR}`s, errors if one is missing, parses durations like `250ms` / `10m`, rejects a scenario with no matching hook, and `redacted()` gives a copy with secrets replaced by `***` for reports.
- [cli.py](../src/ragtomb/cli.py): `init` (writes the template) and `check` (validates a config) work. `run`, `report`, `demo` say "not yet" and exit with code 2, because a broken run must never look like a pass.
- **Your modules** (`detect.py`, `trial.py`, `schedule.py`, `stats.py`) contain only a docstring with the rules from the design doc. No code: you write them in weeks 2 and 3.
- Other modules (`canary.py`, `hooks.py`, `probes.py`, ...) are one-line placeholders for later weeks.
- One addition to the design: an `update` hook, because scenario S3 (change the secret value) needs a way to update a document and the doc's YAML example had none.

## Step 5 · Verification

| Check | Result |
|---|---|
| `pytest` (12 tests on config + CLI) | passed |
| `ragtomb check -c examples/demo.ragtomb.yaml` | passed |
| Demo Python compiles, shell scripts parse, Compose file valid for both profiles | passed |
| Actually running the stack + `week1_check.sh` | **passed 30 Nov**, 3/3 runs back to back, after three fixes (below) |

### What running it for real taught us (30 Nov)

1. **`set -o pipefail` + `tr </dev/urandom | head -c 4` exits 141.** `head` closes the pipe, `tr` dies of SIGPIPE, pipefail turns that into a failure. The token now comes from Python's `secrets`.
2. **`MIN_SCORE=0.35` was too low.** Before the canary was indexed, an unrelated seed doc scored 0.354, slipped past the floor, and that wrong answer was *cached*, so the poll never saw the canary. Measured: unrelated seed docs ≤ 0.38, canary questions ≥ 0.65, so the floor is now 0.5 (in the middle of the gap).
3. **Runs contaminated each other.** A failed run left its canary in the index, and two canaries that differ only in 4 hex characters embed almost identically, so the old one won. Worse, even with the doc gone, the *cached answer* for "What is Project ZEBRA-9FD8's…" was served for "What is Project ZEBRA-0000's…" (similarity 0.91–0.97, above the 0.88 cache threshold). The script now deletes its canary on exit (`trap`) and starts from empty caches. See [06](06-week2-plumbing-and-findings.md) for what this means for ragtomb's canaries.

## Check yourself

1. Which table do the delete/revoke hooks change, and which table does retrieval read? Why is that the root of the retrieval leak?
2. A user asks the exact same question twice, 10 s after the doc was deleted, in the leaky profile. Which layer answers the second time, and how long will it keep doing so?
3. Why does the fixed profile's `ACL_CHECK=query` make deletes visible to retrieval *immediately*, even though the sync worker hasn't run?
4. Why is caching "I don't know" dangerous for ragtomb specifically?
