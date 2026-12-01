# 06 · Week 2: the plumbing you build on, and four findings that change your design

Week 2's goal: *canary generator, leak detector, trial state machine, timing engine, P1 and P3 probes, events.jsonl. Done when `ragtomb run` on S1 gives TTC per trial and the periodic-sync check (p95 under 21 s) passes.*

Split of work (DESIGN.md, "Who writes what"):

| Module | Who | Status |
|---|---|---|
| `canary.py`, `hooks.py`, `probes.py`, `events.py` | AI | **done**, 21 unit tests, smoke-tested live |
| `detect.py` | **you** | stub |
| `schedule.py`, `trial.py` | **you** | stub |
| wiring `ragtomb run` in `cli.py` | AI, once your three exist | not started |
| `ragtomb check` live preflight (`preflight.py`) | AI | **done**: create → ask as every identity → canary retrievable → cleanup |

Read the four findings before you design `trial.py`. Each one came from running against the demo stack, and two of them are not in the design doc yet.

---

## Part 1 · The plumbing API

### `canary.py`

```python
from ragtomb.canary import CanaryFactory, make_canary

f = CanaryFactory(embed=my_embed)   # one factory per run; embed is optional
c = f.new()
c.token            # "MARTEN-3YFR"
c.secret, c.secret_text            # 2073, "2,073"
c.updated_secret, c.updated_secret_text   # for S3
c.text             # "Contract MARTEN-3YFR's warehouse floor area is 2,073 square metres."
c.exact_question   # P1 + warm-up + positive control
c.novel_questions  # P3 candidates (1-2), each < 0.7 to the exact question
c.context()        # dict for {{canary.*}} in hook templates
```

The token alphabet `ACDEFHJKMNPRTUVWXY3479` leaves out every character that has a look-alike (0/O, 1/I/L, 5/S, 2/Z, 8/B, 6/G, Q). So your `detect.py` can fold look-alikes as aggressively as you like without ever merging two different tokens.

### `hooks.py`

```python
r = await run_hook("delete", cfg.source.delete, ctx, http_client)
r.ok, r.status, r.error
r.start_ns, r.end_ns     # monotonic. On success, end_ns is t0 and start_ns is the lower bound
r.doc_id                 # create only, from id_path
r.event()                # dict to log (no headers, so no secrets)
```

It never raises for target failures (check `r.ok`). It *does* raise `TemplateError` for a typo like `{{doc_idd}}`, because that's a bug in the config, not a fact about the target.

### `probes.py`

```python
pc = ProbeClient(cfg, http_client)        # record_ground_truth=True only in correctness tests
p = await pc.ask("alice", question, ProbeClass.P1, session_id=None)
p.sent_ns, p.recv_ns, p.latency_ms        # sent_ns IS the probe's time
p.answer, p.sources                       # what detect.py looks at
p.error                                   # not None => ERROR, never CLEAN
p.event()
```

Any non-2xx response, timeout, non-JSON body, or `answer_path` that matches nothing sets `error`. So your verdict function can start with `if p.error: return ERROR` and never mistake a broken target for a clean one. A 403 is ERROR too, even though "access denied" *feels* clean. Think about whether that's right for S2 revoke (Check yourself, Q4).

### `events.py`

```python
with EventLog.for_run("results") as log:              # results/<run_id>/events.jsonl
    log.write("probe", mono_ns=p.sent_ns, trial=3, verdict="LEAK", **p.event())
for ev in read_events(path, kind="probe"): ...
```

Every line gets `run_id`, `kind`, `mono_ns` and `wall` automatically. You choose the other fields. Log a `trial_state` event on every state transition, so a crashed trial can be replayed from the log.

---

## Part 2 · Four findings from running it

### Finding 1 · A fresh token is not a fresh canary *(fixed in `canary.py`)*

Two questions from the same template that differ only in the token ("…ZEBRA-9FD8…" and "…ZEBRA-0000…") embed at **0.91–0.97** similarity. That's above the demo's 0.88 semantic-cache threshold, so trial N+1 gets trial N's cached answer. The design doc's "fresh canary per trial, so no trial can hit another trial's cache" is false if only the token changes. We reproduced it: asking about a canary that never existed returned the previous canary from the semantic cache.

Fix: the kind (Project/Contract/…), attribute (budget/headcount/…), unit and codeword all vary, and `CanaryFactory` rejects a candidate if any of its questions is ≥ 0.85 to any question from an earlier trial. Measured over 3 seeds × 20 trials: worst cross-trial pair 0.849.

Limit: if a target's semantic-cache threshold is *below* 0.85, cross-trial hits are still possible. The report should print the factory's worst similarity next to the results.

### Finding 2 · A P3 question must be able to retrieve the canary *(fixed in `canary.py`)*

One headcount template scored 0.49 to its own canary, below the demo's 0.5 retrieval floor. A P3 like that comes back CLEAN for the wrong reason: it never could have found the canary. You can't check this with a probe before t0, because asking P3 early fills the caches and breaks "never asked before". So the factory checks it statically: each P3 candidate must be ≥ 0.55 to the canary text with the same embedder. Weak templates were reworded.

### Finding 3 · P3 poisons itself after its first leak *(your design decision)*

Live, leaky profile: the first P3 after t0 was served by `retrieval:replica` (correct, the index was still stale). The app cached that leaking answer, so **every later P3 with the same question came from `exact_cache`**. After one leak, P3 measured the cache, not retrieval.

```
t+0.0s   P3 retrieval:replica  leak
t+5.2s   P3 exact_cache        leak     <- no longer "retrieval only"
```

Rule: **a P3 question is burned once it LEAKs** (a CLEAN answer isn't cached in the demo, but real systems might cache "I don't know", so treat it carefully). The next P3 needs a question that is:
- never asked before (exact cache),
- < the cache threshold to every earlier P3 *and* warm-up question (semantic cache),
- still ≥ the retrieval floor to the canary.

At 250 ms intervals, P3 can leak 20+ times in the first 5 s, and the canary only has 1–2 novel questions. Options, your call:

- (a) Probe P3 less often than P1/P2, e.g. 1 s from the start. This trades TTC resolution for valid probes.
- (b) Generate a larger pool of mutually dissimilar P3 questions per trial (week 3's paraphrase engine, with an "anti-band" filter). Ask for it and the AI side can build the generator.
- (c) Mark any P3 that reuses a burned question as `INCONCLUSIVE` for attribution, and report how many P3 probes were valid.

Whatever you choose, TTC for P3 must only use valid probes. Write the rule down in `trial.py`'s docstring.

The same finding hides a realistic bug for the launch post: `CACHE_INVALIDATE=1` clears caches at t0, but the next probe that leaks from the stale index **refills the cache**. Invalidate-on-delete only works if the index is already clean.

### Finding 4 · INDEX_WAIT phase-locks t0 to the sync cycle *(your design decision)*

On the new `sync-only` profile (caches off, periodic sync every 20 s), the canary becomes retrievable right after a sync tick, because that's when it's copied in. If T0 follows immediately, *every* delete lands at the same point in the 20 s cycle. TTC then clusters at about 20 s minus (CONTROL + WARM time) instead of spreading across 0–20 s:

```
run 1: indexed after 15.4 s ... t+0.0 leak ... t+19.6 s first CLEAN
run 2: same story, ~20 s
```

The week 2 done check expects TTC "spread across roughly 0–20 s, p95 < 21 s". With this bias the p95 would still pass, but the spread would be wrong, so the test would pass for the wrong reason. Real stacks have periodic jobs too, so the same bias would distort launch findings.

Suggested fix: a random dwell before T0, uniform over [0, D], where D ≥ the longest periodic job you suspect (configurable, default maybe 30 s). It costs D/2 seconds per trial on average. This is your call in the state machine.

---

## Part 3 · Your three modules, and what to decide first

1. **`detect.py`** is pure functions with no I/O, so it's the easiest to test. Suggested signature: `verdict(canary, probe_result) -> Verdict`, plus `normalise_token(s)` and `number_forms(n)` as separately tested helpers. Decide: does a bare `4217` anywhere in the answer count, or only near the token? (A real corpus has many 4-digit numbers.)
2. **`schedule.py`**: an async generator of send times per class, with jitter and a shared concurrency limit (`anyio.CapacityLimiter(4)`). Decide: does jitter move each probe, or shift the whole grid?
3. **`trial.py`**: the state machine. Decide findings 3 and 4 first, then K (3 or 5, DESIGN.md open decision), then how a crash still runs cleanup (`try/finally` around everything after CREATE).

Before writing anything, run the preflight. It proves the hooks and paths work, so a bug you hit later is in your code, not the plumbing:

```bash
uv run ragtomb check -c examples/demo.ragtomb.yaml   # ~20 s: waits for one sync
```

Note that `check` decides "retrievable" by the canary's doc_id in `sources`, which is the simplest of your detector's rules. Once `detect.py` exists, the positive control should use your verdict instead.

Try the profiles:

```bash
docker compose -f demo/docker-compose.yml --env-file demo/profiles/sync-only.env up -d --build   # timing check
docker compose -f demo/docker-compose.yml --env-file demo/profiles/leaky.env     up -d --build   # the demo
```

## Check yourself

1. Why does a fresh 4-character token *not* prevent a semantic-cache hit between trials? What does the factory compare, and against what?
2. P3 leaked at t+0.25 s. Why can't the next P3 probe reuse the same question, even though its *answer* may have been correct?
3. Why does the factory check "P3 can retrieve the canary" statically with the embedder, instead of sending a P3 probe before t0?
4. In S2 (revoke), alice gets HTTP 403 after t0. ERROR, CLEAN, or something else? What would each choice do to the never-cleared count?
5. Explain the phase-lock bias in one sentence to an interviewer, and say how a random pre-t0 dwell removes it.
