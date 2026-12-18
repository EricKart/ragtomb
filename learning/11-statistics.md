# 11 · Statistics across trials (`stats.py`)

How many trials become two honest numbers. Read it
next to [src/ragtomb/stats.py](../src/ragtomb/stats.py) and [tests/test_stats.py](../tests/test_stats.py). The
handbook has a [Kaplan–Meier lab](ragtomb-handbook.html#stats) that runs the same maths.

## The question

One trial gives one time-to-clean (TTC). Twenty trials give twenty, and they differ: a delete just before the
sync clears in 1 s, one just after it takes 20 s. The report needs two honest numbers: the **typical** time
(p50) and the **bad but realistic** time (p95).

With twenty finished trials you would sort them and read off the 10th and 19th. The trouble is the trials that
never finish.

## Censoring: what we know about a trial that never cleared

We watched for 60 s and it still leaked. Its TTC is not 60 s. It is *more than* 60 s. That is
**right-censored** data, and both shortcuts lie:

| Shortcut | Trials: 4, 8, >10, 12, >60 | What goes wrong |
|---|---|---|
| Drop them | 4, 8, 12 → p95 = 12 s | Deletes the worst results. The worse the app, the better it looks |
| Call it 60 | 4, 8, 10, 12, 60 → p95 = 60 s | Invents two numbers |
| Kaplan–Meier | p50 = 12 s, p95 = "> 60 s" | Uses exactly what is known |

## Kaplan–Meier in five lines

S(t) = the share of trials **still leaking** after t.

```
at_risk = number of trials;  S = 1
for each time t, in order:
    if d trials cleared at t:   S = S × (1 − d / at_risk)
    at_risk = at_risk − (everyone who cleared or was censored at t)
```

Why multiply? To still be leaking after 12 s, a trial must survive the first step *and* the second *and* the
third. Each factor is the chance of surviving one step, given that you got that far.

Where does the censored trial at 10 s matter? It is in the group at 4 s and at 8 s, so it holds the curve up
there. After 10 s we know nothing about it, so it leaves the group. It never pulls S down.

**Ties.** If one trial clears at 10 s and another is censored at 10 s, the clear comes first: the censored
trial was still being watched at that moment.

**Percentiles.** p50 is the first time S drops to 0.5 or lower, p95 the first time it drops to 0.05 or lower.
If it never does, the answer is "longer than we watched", printed as `> 60 s`.

## Who goes into the curve

| Trial or class ended as | In the curve? | Why |
|---|---|---|
| `cleared` | an event at `ttc_s` | |
| `never_cleared` | censored at `observed_s` | still leaking when we stopped |
| ran out of questions **while leaking** | censored at its last probe (`cut_short`) | we know it leaked at least that long |
| `error` | no, but counted | a crashed app told us nothing |
| `inconclusive` (the control failed) | no, but counted | the trial can't be trusted, even if it has numbers |

**The third row is a bug the review caught.** The first version dropped trials that ran out of questions. But
the *slow* trials are the ones that run out. With TTCs of 8 s, 10 s and "still leaking at 47 s", dropping the
last one reports p95 = 10 s. It was the same mistake as dropping censored trials, through a side door.
Ask of every excluded row: *is it missing because of the thing I am measuring?*

## Two bounds, not one

TTC is an interval: the last LEAK, and the first CLEAN of the final stable run. `stats.py` computes the
percentiles at both ends, and prints the lower one when the gap is wide:

```
28.4 s (≥ 9.0)
```

That is the real trial from note 09, where a dropped connection at 27 s broke the clean run. The point says
28 s, the lower bound says the leak may have ended at 9 s. A wide gap means "look at the log".

## Small samples

With 20 trials p95 is the 19th value, so one unlucky trial can move it. With fewer than 20 it *is* the slowest
trial, and the output says so. Don't quote a p95 from 5 trials without that sentence.

## What the summary looks like

```
scenario  class  leaked  TTC p50         TTC p95         never  flaps  no result  layer (inferred)
delete    P1     2/2     > 44 s          > 44 s          2      0      0          exact_or_semantic_cache
delete    P3     2/2     8.3 s (≥ 4.0)   8.5 s (≥ 4.2)   0      0      0          retrieval
delete    P5     2/2     > 44 s          > 44 s          2      0      0          memory
```

`leaked 2/2` reads "leaked in 2 of 2 measured trials". `load_results("results/<run>/events.jsonl")` rebuilds
all of it from the log, so a new statistic never needs a new run.

## Check yourself

1. Five trials: 3, 6, >6, 9, >30. Work out S after each time, then p50 and p95. (Check in the handbook's lab.)
2. Why does a censored trial change the curve *before* its censoring time but not after?
3. An app crashes after every delete. What would the summary show if errors were counted as censored?
4. Why can dropping "inconclusive" trials be right for a failed control but wrong for a pool that ran out?
5. Someone reports "p95 = 14 s" from 5 trials, 2 of them never cleared. Name two things wrong.
