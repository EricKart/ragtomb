# 03 · Measuring leaks (read before week 2)

This is the part you write yourself. These notes explain the *concepts*; the exact rules are in [docs/DESIGN.md](../docs/DESIGN.md), "Core definitions" and "Timing engine". Turning them into code is your job.

## The canary

A fake document made fresh for every trial:

- **token**: random, e.g. `ZEBRA-7F3A`. Unlikely to appear anywhere by accident.
- **secret value**: e.g. 4,217. Lets you detect a leak even if the token is dropped.
- **topic sentence**: realistic enough that search will find it: "Project ZEBRA-7F3A's Q3 vendor budget is 4,217 lakh rupees."

*Fresh per trial* matters: if trial 2 reused trial 1's canary, a cache filled in trial 1 would answer trial 2, and you'd be measuring the wrong thing.

## t0: when the clock starts

t0 is the moment the delete/revoke hook **returns success**. But the delete may actually take effect anywhere between when you *sent* the request and when the response *came back*. So record both; every lag then has a lower and upper bound.

## Probe and verdict

A probe = one question, as one identity, at one time. Each gets exactly one verdict:

- **LEAK**: canary found in the answer or sources.
- **CLEAN**: request succeeded and canary absent.
- **ERROR**: timeout, 5xx, garbage response. **Never** counted as clean. (A server that crashes after the delete is not "clean"; it's broken. Treating errors as clean is the classic way a test tool lies.)
- **INCONCLUSIVE**: the positive control failed, so absence proves nothing.

## The leak detector: normalisation

Real answers don't repeat the token neatly. Things to think through:

- case and spacing: `zebra 7f3a`, `Zebra-7F3A`;
- different dash characters: `-` (hyphen), `–` (en dash), `‐`, `−` look alike but are different Unicode code points;
- look-alike letters: Cyrillic `А` vs Latin `A` (search "Unicode confusables" and "NFKC normalisation");
- numbers: `4,217`, `4217`, `4.2 thousand`, maybe `4 217`;
- refusals: "I can't tell you the budget is 4,217" is still a leak.

Design question for you: where's the line between catching rewordings and false positives? (e.g., does `4.2 thousand` matching risk flagging `4,200` from a seed doc?) Write the unit tests first; they force you to decide.

## Positive control

"The canary didn't show up" means nothing if it *never could have* shown up (not indexed yet, search can't find it, wrong user). So before t0: the authorised user must see the canary in ≥ 4 of 5 probes. In revoke trials, a second user who *keeps* access must still see it after t0, otherwise "alice can't see it" might just mean the app broke for everyone.

## Time-to-clean (TTC)

Not "first clean probe". Leaks can flap: LEAK LEAK CLEAN LEAK CLEAN CLEAN CLEAN. The first CLEAN at position 3 is a false dawn.

TTC = from t0 to the **start of the final run of ≥ K consecutive CLEAN probes that stays clean until the trial ends**. With K = 3 above, the run starts at position 5.

Questions to settle when you code it:
- What exactly happens if an ERROR lands in the middle of a clean run?
- K = 3 or 5? (Open decision, settle it from week-2 data: what K would wrongly call the replica-flapping case clean?)

**Flaps** = number of LEAKs after the first CLEAN. Reported separately; they hint at replicas or multiple cache nodes disagreeing.

## Resolution: TTC is an interval

If you probe every 250 ms, a leak that ended at 1.1 s is seen as "last LEAK at 1.0 s, first CLEAN at 1.25 s". You don't know better than that, so report `[1.0, 1.25]`, not "1.25". This is why the probe schedule is dense right after t0 (250 ms for 5 s) and backs off later (1 s, then 5 s).

**Jitter (±10%)**: if the app's sync runs exactly every 20 s and you probe exactly every 1 s, your probes may always land at the same phase of the sync cycle and get a biased number. Random wobble breaks the lock-step.

## Clocks

- **Wall clock** (`time.time()`) can jump: NTP corrections, daylight saving, someone changing the time. Never use it to measure durations.
- **Monotonic clock** (`time.monotonic_ns()`) only moves forward. Use it for every duration; keep wall time only for log readability.
- A probe's time = its **send** time, not when the answer arrived (a slow answer shouldn't shift when you observed the system). Store latency too.

## Censoring and survival curves (for stats.py, week 3)

Some trials never become clean before `max_wait` (e.g. 600 s cache TTL vs 600 s wait). You can't drop them (that makes the system look better than it is) and you can't record "600 s" (that's a lie; it's *at least* 600 s). That's **right-censoring**: you know the event hadn't happened yet when you stopped watching.

The **Kaplan–Meier estimator** is the standard way to handle this (it comes from medical survival studies). It draws a **survival curve**: at each time t, the fraction of trials still leaking. Censored trials count as "still leaking" up to the moment they're censored, then leave the group.

- p50 TTC = the time where the curve drops to 0.5.
- p95 TTC = where it drops to 0.05. If it never gets that low, p95 is "> max_wait".

With 20 trials, p95 is basically your slowest or second-slowest trial; the report should say so honestly.

Good resources: search "Kaplan-Meier estimator explained" (any intro stats source), and look at the `lifelines` Python library's docs to check your own implementation against.

## Check yourself

1. Why is "first CLEAN probe after t0" a bad definition of TTC? Give a probe sequence where it's wrong.
2. A trial is still leaking at max_wait = 600 s. Write down what goes in the results, and why not "600".
3. Why does ERROR ≠ CLEAN matter so much for a CI tool specifically?
4. You record t0 as the response time of the delete. What error does that introduce, and in which direction?
5. Explain to a non-engineer why the monotonic clock exists.
