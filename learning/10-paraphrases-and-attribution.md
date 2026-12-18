# 10 · Paraphrases, question pools, revoke/update, and which layer leaked

Week 3, part 1. Code: `paraphrase.py`, `attribution.py`, the week 3 parts of `trial.py`, `ragtomb run`.
Tests: `tests/test_attribution.py` (rules on hand-made timelines) and `tests/test_layers.py` (whole trials
against a fake target with a real exact cache, a "semantic" cache and a lagging index).

## The one rule behind everything here

> **A question can only test a layer until it has leaked once.**

When the target answers a question with the canary, it may write that answer into its caches. Asking
the *same* question again (or one very close to it) after that measures the cache that was just filled,
not the layer you meant to test. So:

- **P1** (the exact question, asked at WARM before t0) is never retired. It's *meant* to hit the
  exact cache: the question is "how long does a cached answer survive the delete?"
- **P2**, **P3** and **P5** draw from **pools** and **retire** questions.

## P2: paraphrases, for the semantic cache

A semantic cache matches a new question to a cached one by embedding similarity (threshold 0.88 in the
demo). P2 asks a *different wording* of the exact question: it misses the exact cache (string key)
but can still hit the semantic cache (vector match).

**Design change (finding 6).** DESIGN.md said to warm the paraphrases too. But the exact cache stores
*every* answered question, so a warmed paraphrase sits in the exact cache, and P2 would just
repeat P1. So **P2 is never asked before t0.** Before t0, the semantic cache holds the exact
question's answer (from WARM). After t0, a P2 paraphrase that leaks while retrieval is already clean
can only be the semantic cache serving that pre-t0 entry.

**Band 0.85–0.995, not 0.85–0.95.** Measured with all-MiniLM-L6-v2: natural paraphrases of our
questions score 0.87–0.99, mostly *above* 0.95. The upper cap only needs to rule out a near-identical
string; any different wording already misses the exact cache. The lower bound is what matters: it
must be above the target's semantic threshold, or P2 tests nothing.

## P3: novel questions, for retrieval only

P3 must be **far from everything cached** (< 0.70 to the exact question, < 0.85 to every P2 and every
other P3), yet **close enough to the document** (≥ 0.55) for retrieval to find it.

The hard part: questions about the same fact are close to each other. Twelve natural phrasings
measured 0.84–0.97 apart. So each P3 is a **core** (names the *unit*, avoids the attribute's own words:
the "unit trick" from note 08) plus a **context phrase**:

```
Give me the count of engineers linked to Contract VIPER-YVVX, for the board pack?
Quick sanity check: Write down Contract VIPER-YVVX's number of engineers.
```

`build_probe_sets()` embeds all candidates once (~0.2 s) and picks greedily, keeping a candidate only if
it passes all three distance rules against everything already kept. Measured: 12 P2 and 10–20 P3 per
canary. Without an embedder, P3 falls back to the canary's 1–2 pre-measured questions (and is often
inconclusive, like in week 2).

## When to retire (findings 3 and 7)

- **P3 is always retired after a LEAK.** Retrieval leaked; the answer may now be cached; the question
  is burned.
- **P2 is retired after a LEAK, unless retrieval was already clean before it was sent.** If
  retrieval was clean, the leak came from a cache filled before t0, which is exactly what P2 should
  keep measuring. If retrieval was still leaking, that P2 answer may have *refilled* the semantic cache
  with fresh canary content, so the question is burned.
- **The send-time race (finding 7).** The first version checked "is retrieval clean?" when the P2
  *response* arrived. A slow P2 response could see a newer P3 CLEAN that arrived in the meantime, even
  though retrieval was leaking when P2 was *sent*. Fix: use only P3 probes **sent before** this P2 was
  sent. Since finding 9 the last K of them must all be CLEAN.
- **Backoff.** Each retirement doubles a wait (min 0.5 s, capped at `max_backoff`) before that class
  probes again, so a cache the leak may have just filled isn't hit at once by the next question.
  A CLEAN halves the wait rather than resetting it, so a flapping target can't drain the pool.

Also observed: **invalidate-then-refill.** A target that invalidates its cache on delete but still has a
stale index will *refill* the cache from that stale index on the next miss. The refilled entry then
outlives the index. That's a real bug class, and the retirement rules are what stop ragtomb from
confusing it with retrieval.

## Which layer leaked: black-box attribution

All we can see is answers. The trick: **P3 is a live timeline of retrieval's state.** A P3 question
was never asked before and is far from all cached questions, so only retrieval can answer it. The
latest P3 verdict at time *t* says whether retrieval was still leaking at *t*.

| What we see | Label |
|---|---|
| P3 leaks | `retrieval` |
| P3 leaks again after it had gone CLEAN | `retrieval_replica?` (a flap: a lagging replica is the usual cause) |
| P1/P2 leak only while P3 still leaks | `retrieval` (`retrieval_replica?` if P3 flapped) |
| P2 leaks while P3 is already CLEAN | `semantic_cache` |
| P5 leaks while P3 is already CLEAN | `memory` |
| P1 leaks while P3 CLEAN, P2 CLEAN | `exact_cache` |
| P1 leaks while P3 CLEAN, P2 also leaking from a cache | `exact_or_semantic_cache` (can't tell apart from outside) |
| no P3 verdict at that moment | no evidence either way |

Every label is **inferred (black-box)**. The demo's `X-Served-By` header is the ground truth to check
these against; `CONSISTENT_WITH` in `attribution.py` maps each label to the header values that agree
with it, in `tests/test_ground_truth.py` (note [12](12-correctness-tests.md)).

**Finding 9: one CLEAN is not proof (16 Dec).** With reads split between a clean primary and a stale
replica, P3 gets lucky CLEANs. The first version trusted the latest P3 verdict, so a system with *no
cache at all* was labelled `exact_cache` and `semantic_cache`. Now, once P3 has flapped, retrieval counts
as clean only from the K-th CLEAN of P3's final run. If there is no such run, there is no evidence of a
cache. The cost: a real cache behind a flapping replica is only named if it outlives the flapping.

**The bug the layered test caught.** P1 kept coming out `exact_or_semantic_cache` when only the exact
cache existed. Timeline: P2 leaked at 0.25 s (retrieval still leaking, so retrieval served it), P3
turned CLEAN at 0.45 s, the next P2 probe was at 0.49 s. A P1 leak at 0.46 s looked up "P2's latest
state", found the 0.25 s LEAK, and concluded the semantic cache might be serving. Fix: a P2 leak counts
as semantic-cache evidence only if retrieval was already clean when that P2 was sent. Lesson: when you
combine timelines, ask *what each observation is evidence of*, not just *what it was*.

## Revoke (S2) and update (S3)

- **Revoke:** alice (first identity) loses access at t0; we measure how long alice still gets the
  canary. **bob** (second identity) is control B: he keeps access, so he must keep getting it. If bob's
  leak ratio after t0 falls below 0.8, the trial is INCONCLUSIVE: the doc vanished for everyone, so
  we're not measuring an ACL change. The line shows `bob-control 12/12`.
- **Update:** the doc's secret changes at t0. Only the **old** secret counts as a leak. `new_value_s`
  is when a probe first showed the new value. If it's much later than TTC, there's a window where the
  system answers with *neither*.

## `ragtomb run` now

```bash
uv run ragtomb run -c examples/demo.ragtomb.yaml -n 2 --max-wait 60s --dwell 5
```
Runs every scenario that has a hook in the config. One line per trial with P1, P2 and P3, each with
TTC and inferred layer, plus `bob-control` (revoke) and `new-value` (update). Then a summary per
scenario and class from `stats.py` (note [11](11-statistics.md)).

Since 19 Dec there is a fourth pool, the wait questions, and P3 is larger: see
[note 09](09-timing-engine.md), "Two gaps closed".

**Since 19 Dec, `retrieval` needs a P3 that leaked.** If every leak came before P3 had said anything, and P3 never leaks
later, the layer is `unknown`. See finding 15 in [note 14](14-looking-inside-the-stores.md).

## Live check (6–8 Dec): all three demo profiles

| Profile | What it has | P1 | P2 | P3 |
|---|---|---|---|---|
| leaky | exact + semantic cache (600 s, no invalidation), 20 s sync | never cleared · `exact_or_semantic_cache` | never cleared · `semantic_cache` | ~20 s · `retrieval` |
| sync-only | caches off, 20 s sync | 17–19 s · `retrieval` | ~19 s · `retrieval` | ~20 s · `retrieval` |
| fixed | caches invalidated, ACL checked at query time, event sync | clean | clean | clean |

All three scenarios ran on each profile; bob's control stayed at 100% in every revoke trial. Two things
to notice: P3 TTC equals the sync interval (P3 really is measuring the index), and in sync-only P2/P3
clear a little *later* than P1. That's the retirement backoff: after a leak, the class waits before
its next probe, so its TTC is measured a bit more coarsely.

## P5: conversation memory (18 Dec)

A chat can keep answering from its own history after the document is gone. P5 is a follow-up in a chat
that discussed the canary before t0.

**The matched control.** A P5 leak could also come from a cache or the index. So P5 questions obey the
same distance rules as P3 (< 0.70 to the exact question, < 0.85 to every other P2, P3 and P5 question).
Any cache that could answer P5 could answer P3. The *only* difference is the chat, so "P5 leaks while P3
is clean" can only be memory. P5 is also ≥ 0.50 to the exact question, so a memory that recalls by
similarity can find the old turn.

**How it runs.** WARM opens up to 8 chats and asks the exact question in each. After t0 each follow-up is
asked in its own chat. Retirement follows P2's rule, and the chat goes with the question: an answer from
a stale index may be written into the chat, and asking there again would measure our own write.

**The last two questions are held back (finding 11).** Before retrieval is clean, a P5 leak says nothing
about memory, and each one costs a question. In one live trial the stale index used up all six. Now the
last two wait until P3 says retrieval is clean (or until P3 itself runs out).

**Two wording rules, both learned while building it:**
- *The answer must contain the exact figure.* Early follow-ups such as "is it above ten thousand?" or
  "split it over four quarters" let an LLM leak without saying the secret. The detector would say CLEAN.
- *The question must name the canary.* "What was that figure again?" is natural, but it is the same text
  in every trial, so a semantic cache would mix trials up.

**Room is limited.** P3 and P5 compete for questions that are all far apart. P3 is the sensor for every
label, so it picks 13 first, then P5 takes up to 8, then P3 continues to 20. Measured over 90 canaries:
P5 6–8, P3 10–20.

**Limits.** P5 needs `{{session_id}}` in the `ask` config and the embedder; otherwise it is left out and the
CLI says so. Apps that choose the session ID themselves aren't supported yet. The chats can't be
deleted afterwards, so they stay in the target until it expires them.

## P4: sources only (18 Dec)

P4 is not a question. A probe is a *source-only* leak if the citations contain the canary but the answer
gives nothing away ("I don't know", citing the deleted document). It is still a leak: the document's
existence is visible. Each class counts them, and the CLI shows `sources-only=N`.

DESIGN.md says a canary in the sources proves the **retrieval layer** leaked. That is wrong: cached and
remembered answers carry their old sources too. So P4 never sets a label.

## Live check with memory (18 Dec)

| Setup | Trials | P1 | P2 | P3 | P5 |
|---|---|---|---|---|---|
| sync-only + `MEMORY_RECHECK=0` (memory is the only lasting fault) | 5 delete | 6–11 s · `retrieval` | 9–13 s · `retrieval` | 8–14 s · `retrieval` | **never cleared · `memory`** |
| leaky, delete and revoke | 4 | never · `exact_or_semantic_cache` | never · `semantic_cache` | 8–9 s · `retrieval` | never · `memory` |
| leaky, update | 2 | never · `exact_or_semantic_cache` | never · `semantic_cache` | 9–15 s · `retrieval` | 13–14 s · `retrieval` |
| sync-only | 3 delete | 6–13 s · `retrieval` | 9–14 s · `retrieval` | 8–13 s · `retrieval` | 9–15 s · `retrieval` |
| fixed | 6 | clean | clean | clean | clean |

All 20 trials completed, and every label agreed with the demo's `X-Served-By` header. That header was
recorded with a throwaway script; the repeatable check is note [12](12-correctness-tests.md).

- **The first row is the point of P5.** Without it, ragtomb would have called this app clean after 14 s.
- **Why does update show no memory leak?** The demo uses memory only when the old turn matches better than
  the index does. After an update the index holds the new document, which matches well, so it wins. After
  a delete the index has nothing.

After finding 11 was fixed, 6 more delete trials on leaky all ended in `memory`. In 5 of them P5 was down
to its last two questions.

## Check yourself

1. Why would warming P2 make it identical to P1? Which cache does each layer key on?
2. Why does P1 never get retired, but P3 does after one leak?
3. A P2 probe leaks. When is that a reason to retire the question, and when isn't it?
4. Explain the send-time race in one sentence. Why is "send time" the right moment to judge?
5. Why can't ragtomb tell an exact-cache leak from a semantic-cache leak when both P1 and P2 leak
   after retrieval is clean?
6. In revoke, what would it mean if bob's control fell to 2/12, and why is the trial then not a
   result?
7. P3 needs ≥ 0.55 to the *document* but < 0.70 to the *exact question*. Why both?
8. Why do P5 questions follow P3's distance rules? What could you no longer conclude if they were closer
   to the exact question?
