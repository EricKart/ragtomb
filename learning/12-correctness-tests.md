# 12 · Is ragtomb right? The correctness tests

How ragtomb itself is tested: by measuring an app whose answers are already known.
Code: [tests/test_ground_truth.py](../tests/test_ground_truth.py) (the live demo) and
[tests/test_exit_codes.py](../tests/test_exit_codes.py) (no Docker).

## The idea: an answer key

A thermometer is checked in ice water, where the answer is known. ragtomb's ice water is the demo app:

- **Known time.** With a sync every 20 s and no caches, a delete at a random moment must clear after 0–20 s.
- **Known silence.** The `fixed` profile has no leak, so any LEAK is a false alarm.
- **Known layer.** The demo puts the layer that answered in a response header, `X-Served-By`.

ragtomb must never use the header while measuring, because real apps don't send it. Only these tests record it
(`record_ground_truth=True`), and they compare it *after* the trial, when the label is already fixed.

## What "the layer is right" means

A probe class gets one label per trial, but its leaks can come from several layers. A typical P5:

```
0.2 s  0.8 s  2 s  4 s  8 s  |  14 s  15 s  16 s  ...  45 s
retrieval (stale index)      |  memory ───────────────────→     label: memory
```

So there are two ways to mark it, and the tests use both:

| Check | Counts | A P5 like the one above |
|---|---|---|
| **Per leak** (the design's rule) | every leaking answer must match the label | 5 wrong, about 30 right |
| **Per label** | the *last* leak must match the label | right |

Per leak is strict: it punishes a correct label for the early leaks. Per label asks what a user wants to know:
*which layer kept leaking the longest?*

## Results, 18–19 December

| Check | Needed | Measured |
|---|---|---|
| Layer, per leak (leaky app, 21 trials) | ≥ 95% | **97.8%** (2,598 of 2,657) |
| Layer, per label | ≥ 95% | **84 of 84** |
| Memory is the only lasting fault (5 trials) | always `memory` | 5 of 5 |
| Fixed app, 60 trials | 0 leaks | **0** |
| Sync every 20 s, 20 trials | p95 < 21 s, spread over 0–20 | **p95 16.4 s**, from 0.3 to 20.1 s |
| Event sync, 20 trials | every class < 1 s | slowest 0.17 s |

The leaky and memory-only rows were measured on the final code. The other three were measured just before the two
fixes below, which change which topic is drawn and how connections are reused, not how answers are judged or timed.

57 of the 59 "wrong" leaks are early P5 leaks from the stale index, as in the drawing above. Per label, the
memory-only app is 20 of 20, but per leak only 93%: few other leaks dilute the early P5 ones. That is why that
test checks labels only.

## The first run failed, and that was useful

2 of the 21 leaky trials were INCONCLUSIVE, above the 5% limit. The tempting fix was a looser limit. The cause
was **finding 12**:

1. Trial 1 asked about a *Q3 vendor budget*. Its document was deleted at the end, but the index stays stale for
   up to 20 s.
2. Trial 2 drew *Q3 vendor budget* too. Its own document wasn't indexed yet, so the closest match was trial 1's.
3. The app cached that wrong answer under trial 2's question for 10 minutes. The right one could never appear.

On the same topic, an old document is close enough to answer (≥ 0.5) for 76% of pairs. Across topics, almost
never. So a new canary now avoids the last three topics. The rerun completed 21 of 21.

## Our own client caused errors (finding 13)

Twice a probe failed with "server disconnected". httpx and the demo's server both close idle connections after
5 s, and after the first minute ragtomb probes every 5 s. A probe could go out just as the server hung up. In a
test with 1,500 requests, 25 failed. With idle connections closed after 2 s, none did. This is also the
likely cause of the trial in note 09 that reported 28 s for a leak that ended at 9 s.

## Broken apps must never look clean

`test_exit_codes.py` runs the real `ragtomb run` command against a small fake app over HTTP:

| The app | Exit code | Trial |
|---|---|---|
| forgets at once | 0 | ok, no leaks |
| answers 500 to everything after the delete | **2** | error |
| never indexes the document | **2** | inconclusive |
| leaks for ever | 0 | ok, `never_cleared` |

The last row surprises people. Exit 0 means "the measurement worked". Failing a build *because of* a leak needs a
target such as `delete.p95 < 60s`, which gives exit code 1 ([13](13-reports-and-slos.md)).

## A gap these tests found

Probe events in `events.jsonl` had a trial number but no scenario. Trial numbers restart for every scenario, so
"delete 0" and "revoke 0" could not be told apart afterwards. Both are now in every event. Nothing had needed
it before, which is why a *second consumer* of a data format is such a good test of it.

## What this does not prove

- **It is our own demo.** It was built with the faults ragtomb looks for. Finding 10 (an app that repeats the
  question) shows what a demo can hide. Week 5 tests real stacks.
- **A label can be right for the wrong reason.** `exact_or_semantic_cache` matches either cache, so it is an easy
  mark. The harder ones are `semantic_cache`, `retrieval` and `memory`.
- **Slow indexes are barely tested.** A 90 s sync and cached misses were each run only a few times (19 December):
  P3 cleared at 85.3 s and 85.7 s, with 8 of 8 labels right (2 trials). It still had questions left, so the stretching itself is only tested in simulation. 3 of 3 trials completed, the behaviour was detected each time, and 12 of 12 labels were right.

## Run it yourself

```sh
RAGTOMB_DEMO=1 RAGTOMB_DEMO_TRIALS=1 uv run pytest tests/test_ground_truth.py -v -s   # smoke test, ~10 min
RAGTOMB_DEMO=1 uv run pytest tests/test_ground_truth.py -v -s                         # the real one, ~80 min
```

The tests start their own copy of the demo on port 8100 and delete it afterwards. To go faster, run parts side by
side with different ports: `RAGTOMB_DEMO_PORT=8101 ... -k fixed`. Three at once is fine on a 10-core Mac.

## Check yourself

1. Why would it be cheating to read `X-Served-By` during a trial, even only "to save time"?
2. The fixed profile gives zero leaks in 60 trials. Which kind of mistake does that rule out, and which not?
3. P5 is labelled `memory`, and 5 of its 35 leaks came from retrieval. Is the label wrong? Argue both sides.
4. Why do the periodic-sync trials need a random wait of a *whole* 20 s cycle? What would a fixed wait show?
5. Why is exit code 2 different from 1?
