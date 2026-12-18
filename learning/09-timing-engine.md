# 09 · The timing engine (`schedule.py`, `trial.py`, `ragtomb run`)

Written by the AI on 6 Dec 2026, because you asked it to keep going (the design doc had reserved `schedule.py` and `trial.py` for you). This note explains each decision so you can defend it. Read it next to [src/ragtomb/trial.py](../src/ragtomb/trial.py) and [tests/test_trial.py](../tests/test_trial.py).

## The state machine

```
SETUP → CREATE → INDEX_WAIT → SETTLE → CONTROL → WARM → DWELL → T0 → POLL → DONE
  │        │          │         │        │                       │       │
  │        │          │         │        └ < 4/5 leak → INCONCLUSIVE     │
  │        │          │         └ never steady → INCONCLUSIVE     │
  │        │          └ not retrievable in 120 s → INCONCLUSIVE   │
  │        └ hook fails → ERROR                 hook fails → ERROR │
  └──────────────── cleanup ALWAYS runs (try/finally, shielded from cancellation) ┘
```

| State | What happens | Why |
|---|---|---|
| CREATE | create hook → `doc_id` | |
| INDEX_WAIT | ask the exact question every 1 s until the detector says LEAK | the canary has to be findable before its absence means anything |
| SETTLE | exact question until 8 hits in a row, then 4 spare P3 questions in a row | finding 8: one hit may come from the primary while a replica is still missing the canary |
| CONTROL | 5 more asks, at least 4 must LEAK | the positive control: a flaky target would look "clean" for the wrong reason |
| WARM | ask the exact question once more | fills the caches like real traffic would. **P3 is never asked before t0**, which is what makes it "novel" |
| DWELL | wait a random time in [0, 30 s] | finding 4, see below |
| T0 | delete hook; record its start and end | t0 = end of a successful call; the hook's latency is the uncertainty in t0 |
| POLL | each probe class on its own schedule, until a stable CLEAN run and ≥ 30 s observed, or max_wait | |

Each probe goes through the **Pacer**: at most 4 requests in flight and 20 starts per second, so the probing doesn't change what it measures.

## The schedule

Gaps of 250 ms for the first 5 s after t0, 1 s up to 60 s, then 5 s, each with **±10% jitter drawn per gap**. Jitter moves each gap, not the whole grid: a shifted grid still has a fixed period, and could line up with the target's periodic jobs.

## TTC, exactly

`time_to_clean(observations, t0, k=3)` is a pure function (easy to test, and it can rebuild results from the event log):

1. Keep the probes sent after t0, in send-time order.
2. Walk back from the end, counting CLEANs. If at least **K = 3**: the run's first CLEAN is the TTC point, and the last LEAK before the run is the lower bound. The true TTC is somewhere in **[lower bound, point]**, so the report shows both.
3. Otherwise, if the last K probes are all ERROR, or at least half of all probes errored, the outcome is **ERROR**. A broken target is never "clean" and never "never cleared".
4. Otherwise it's **never cleared** (censored at the last probe time: "still leaking at 90 s").

Other rules:
- **ERROR breaks a CLEAN run.** An error is not evidence of clean.
- **Flaps** = LEAKs after the first CLEAN (replicas or caches disagreeing).

| Probes after t0 | Outcome |
|---|---|
| L L L C C C | cleared, TTC 4 s, ≥ 3 s |
| L C C L C C C | cleared at 5 s, 1 flap |
| L C C E C C | never cleared (the ERROR broke the run) |
| L L E E E | ERROR |

## The two design findings, resolved

**Finding 4: phase-lock → DWELL.** INDEX_WAIT ends right after the target's periodic sync, so deleting immediately always hits the same point of its cycle. A random dwell in [0, 30 s] fixes this. The first live run shows it working: TTCs of 8.1, 13.8 and 17.2 s, spread across the 20 s cycle instead of bunched at about 20 s.

**Finding 3: P3 burning.** After a P3 question LEAKs, the target may have cached that leaking answer, so asking it again would measure the cache. Each leaked P3 question is retired, and the next one is used. When none are left, P3 is reported **INCONCLUSIVE ("pool exhausted")**, never a guessed number.

**Known limit (week 3):** a canary has only 1–2 P3 questions, and at 250 ms a stale index burns both within half a second. So today **P3 is inconclusive in nearly every trial**. The fix belongs with week 3's paraphrase work: a pool of 8–10 P3 questions per canary, each < 0.7 to the warm-up questions and below the cache threshold to each other.

## `ragtomb run`

```bash
uv run ragtomb run -c examples/demo.ragtomb.yaml -n 20 --max-wait 90s
```
One line per trial (status, P1 and P3 outcomes, dwell), then a P1 summary. Since 18 Dec the summary comes from `stats.py` (Kaplan–Meier, note [11](11-statistics.md)); the first version simply dropped trials that never cleared. Everything goes to `results/<run-id>/events.jsonl`. The exit code is 2 if any trial was inconclusive or errored.

## Week 2 done check (6 Dec): passed

`ragtomb run -n 20 --max-wait 90s` on the `sync-only` profile: all 20 trials cleared. P1 TTC min 4.0 s, p50 12.3 s, **p95 18.3 s** (target < 21 s), max 20.0 s. Trial #7 drew a dwell of 0.2 s and measured 20.01 s, which is the phase-lock bias showing up in exactly the one trial that barely dwelled. P3 was inconclusive in all 20 (the pool limit above).

## SETTLE (finding 8, 16 Dec)

With reads split between a primary and a replica 10 s behind, INDEX_WAIT stopped at one lucky hit. Then:

- **With caches**, that hit was cached and answered every CONTROL question. The trial looked fine, but P3 could be CLEAN right after t0 because the canary *had not reached the replica yet*. A false clean.
- **Without caches**, CONTROL hit the stale replica and most trials were INCONCLUSIVE.

SETTLE asks in two stages. First the exact question, until 8 hits in a row: this costs nothing, and where nothing is cached it already waits out the replica. Then 4 spare P3 questions in a row, which no cache can answer. Those are spent and never asked after t0, so the P3 pool limit went from 16 to 20. Cost: about 5 s per trial on a steady target, 5–21 s with the slow replica.

Live after the fix: 12/12 slow-replica trials completed, and P3's first answer after t0 was LEAK in all of them. `sync-only` (3), `fixed` (2) and `leaky` (2) gave the expected results.

**Known limit, one late ERROR.** An ERROR breaks a CLEAN run. In one live trial a dropped connection at 27 s gave P1 a TTC of 28.4 s although its last LEAK was at 9.0 s. The lower bound shows it. `stats.py` prints both ends when they are far apart.

## Two gaps closed (19 Dec)

**An index that lags a minute or more.** P3 needs a new question after every leak. At 5 s apart, 12 questions lasted
about 47 s, and then nothing could be blamed on a cache. Two changes:

- **More questions.** An unrelated opening ("Lunch was excellent. ...") moves a question away from its siblings and keeps
  its meaning. The typical pool went from about 16 to about 27.
- **Spread out the last five.** They are spaced evenly in log time up to 90% of `max_wait`. Early precision stays, and
  the sensor lasts. The price is a wide interval late in a trial, and the report shows it.

Live, with a sync every 90 s: P3 cleared at 85.3 s and 85.7 s, with 8 of 8 labels right (2 trials). It still had questions left, so the stretching itself is only tested in simulation.

**Finding 14: an app that caches "I don't know".** INDEX_WAIT asked the exact question once a second. If the app stores
the first "I don't know", that question stays unanswered long after the document arrives, and every trial is
INCONCLUSIVE. The act of measuring changed the thing measured.

- INDEX_WAIT now asks separate **wait questions**, far (< 0.85) from all others, and moves to a fresh one as time passes.
  A cached miss spoils only itself. The exact question is first asked in CONTROL.
- If an old wait question still misses while a fresh one hits, the app caches misses. The summary says so.
- After t0 the trap is reversed: one lucky CLEAN gets cached and repeats for ever. For such an app, P3 needs three
  *different* questions to be CLEAN.
- For the same reason a question that missed in SETTLE is never used after t0.

Live, on the leaky app with `CACHE_MISSES=1`: 3 of 3 trials completed, the behaviour was detected each time, and 12 of 12 labels were right.

**Leftover canaries.** Ctrl-C cleans up, but a hard kill can't. A canary left by a killed run kept answering later trials' questions. The INCONCLUSIVE reason now names it, so you can delete it.

## Check yourself

1. Why does INDEX_WAIT happen *before* CONTROL, and why isn't one successful INDEX_WAIT probe enough as a positive control?
2. Why does ERROR break a CLEAN run instead of being skipped?
3. The report says "13.78 s (≥ 12.71)". What exactly do the two numbers mean, and what sets the gap between them?
4. Why is P3 retired after a LEAK but not after a CLEAN?
5. Why random dwell rather than a fixed dwell of 10 s?
6. Why must cleanup be shielded from cancellation?
