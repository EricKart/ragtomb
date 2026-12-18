# 13 · Reports and pass/fail limits

How a pile of measurements becomes a decision a CI job can act on. Read it next to
[slo.py](../src/ragtomb/slo.py), [report/](../src/ragtomb/report/) and
[test_slo.py](../tests/test_slo.py).

## Try it

```sh
uv run ragtomb run -c examples/demo.ragtomb.yaml -n 1 --max-wait 75s --slo "delete.p95 < 60s"
echo $?                                          # 1 on the leaky profile
uv run ragtomb report --html --junit --json      # files for the latest run, without probing again
uv run ragtomb report --slo "delete.P3.p95 < 30s"   # judge an old run by a new rule
```

`report` reads only `events.jsonl`. That is why every probe is logged: a new question about an old run costs nothing.

## A rule

```
delete.p95 < 60s          the worst question class of the delete scenario
delete.P3.p95 < 30s       only P3
revoke.never_cleared == 0
```

Metrics: `p50`, `p95`, `never_cleared`, `leaked`, `flaps`. Operators: `<`, `<=`, `==`. Anything else is refused when
the config loads, because a misspelled rule that is silently skipped looks exactly like a rule that passed.

Without a class, the **worst** class counts. An average would let a clean P3 hide a leaking cache.

## Three answers, not two

You watch for 45 s. A trial still leaks at the end. Is `p95 < 60s` met?

Nobody knows. It may clear at 46 s or never. So each metric is a **range** of values it could really have:

| What was seen | p95 could be | `p95 < 60s` |
|---|---|---|
| cleared at 20 s | 20 | PASS |
| still leaking at 70 s | above 70 | FAIL |
| still leaking at 45 s | above 45 | **UNDECIDED** |
| never measured | anything | **UNDECIDED** |

PASS needs the whole range inside the limit, FAIL the whole range outside. The same idea covers a class that ran out
of questions: it may or may not have cleared later, so it adds one to the *top* of `never_cleared`, not the bottom.

Without the third answer, a shorter `--max-wait` would turn a leaking app green. ragtomb warns at the start when
`max_wait` is too short to decide a rule.

## Exit codes

| Code | Meaning | What to do |
|---|---|---|
| 1 | a rule is broken | fix the app |
| 2 | nothing is broken, but something is unknown: a bad or missing trial, or an undecided rule | fix the test |
| 0 | every planned trial worked and every rule passes | nothing |

**Why does 1 beat 2?** Say 19 trials show a leak and one had a dropped connection. The leak was still measured, and
"inconclusive" would hide it. The reverse never happens: one bad trial is enough to stop a 0.

With no rules, 0 only means "the measurement worked".

## The HTML report

One file with no outside scripts or fonts, so it opens straight from a CI artifact.

- **One small chart per class**, all on the same time axis. Four lines in one chart would need four colours, and the
  fourth could not be told apart by a colour-blind reader (checked with a validator, not by eye).
- **The evidence**: every answer of every trial. Leaks are thick, cleans thin, so it also reads without colour.
- **Everything is escaped.** Reasons and answers come from the app under test. Without escaping, that app could put a
  script into your report.
- **The address is cut to host and path**, because a query string can hold a key.

**JUnit** is the XML that CI systems show as test results. A broken rule is a `failure`, anything unknown is an
`error`, and neither ever shows as passed.

## Check yourself

1. `delete.p95 < 60s`, 20 trials, `--max-wait 60s`, one trial never clears. Which status, and why not FAIL?
2. Why must `delete.leaked == 0` be UNDECIDED if P2 crashed in every trial and the others were clean?
3. P2 crashed in every trial and P1 leaked. Now what is it?
4. A colleague wants `report` to exit 1 on a broken rule as well. Name one case where that helps and one where it hurts.
5. Why is a typo in a rule more dangerous than a typo in a URL?
