# Learning notes for ragtomb

These notes explain what we are building, why each piece exists, and the concepts behind it. They grow as the project grows: every week adds a walkthrough of what was built and notes on any new concepts.

## Read in this order

| # | File | What you get from it |
|---|---|---|
| 0 | [00-the-big-picture.md](00-the-big-picture.md) | The problem, the product, and the 5-week roadmap |
| 1 | [01-week1-walkthrough.md](01-week1-walkthrough.md) | Step by step: what was built in week 1 and how a request moves through it |
| 2 | [02-rag-and-where-leaks-hide.md](02-rag-and-where-leaks-hide.md) | RAG, embeddings, vector search, caches, replicas, ACLs, memory, and how each one leaks |
| 3 | [03-measuring-leaks.md](03-measuring-leaks.md) | Canary, t0, probes, verdicts, TTC, censoring, survival curves, p95. **Read before week 2**, because you write this code |
| 4 | [04-the-tech-stack.md](04-the-tech-stack.md) | Docker Compose, Postgres replication, pgvector, Redis, FastAPI, Pydantic, Typer, uv, pytest |
| 5 | [05-hands-on-exercises.md](05-hands-on-exercises.md) | Things to run against the demo stack, with predictions to make first |
| 6 | [06-week2-plumbing-and-findings.md](06-week2-plumbing-and-findings.md) | The canary/hooks/probes/events API you build on, and four measured findings to settle **before** you write `trial.py` |
| 7 | [07-landscape-and-positioning.md](07-landscape-and-positioning.md) | Who else works on this, what is still unique to ragtomb, how to position it |
| 8 | [08-the-leak-detector.md](08-the-leak-detector.md) | How `detect.py` decides LEAK/CLEAN/ERROR: normalisation, token regex, number parsing, S3 rule, and the P3 template bug it found |
| 9 | [09-timing-engine.md](09-timing-engine.md) | The trial state machine, probe schedule, exact TTC rules, how findings 3, 4 and 8 were resolved, and `ragtomb run` |
| ★ | [ragtomb-handbook.html](ragtomb-handbook.html) | **Start here.** The interactive bible: every concept from zero with labs, quizzes and flashcards, a recorded real run, all modules and tests, a hands-on guide, and what is left. Open it in a browser |
| 10 | [10-paraphrases-and-attribution.md](10-paraphrases-and-attribution.md) | P2/P3 question pools, when to retire a question, black-box layer attribution, revoke and update, memory probes |
| 11 | [11-statistics.md](11-statistics.md) | Censoring, Kaplan–Meier, p50 and p95, and the side door through which slow trials nearly vanished |
| 12 | [12-correctness-tests.md](12-correctness-tests.md) | How we know ragtomb is right: the demo's answer key, what was measured, and what it doesn't prove |
| 13 | [13-reports-and-slos.md](13-reports-and-slos.md) | Pass/fail limits, why there are three answers and not two, exit codes, and the HTML and JUnit reports |
| 14 | [14-looking-inside-the-stores.md](14-looking-inside-the-stores.md) | Checking a guess against Postgres and Redis, the two rules against false proof, and finding 15 |
| 15 | [15-one-command-and-ci.md](15-one-command-and-ci.md) | How the demo fits in a minute, a safe GitHub Action, and CI that tests the tester |
| 16 | [16-real-stacks-and-leaks-across-documents.md](16-real-stacks-and-leaks-across-documents.md) | The real test stacks, the stand-in model, leaks that name no source (finding 16), and an app that answered with a different, deleted document (finding 17) |
| — | [JOURNAL.md](JOURNAL.md) | Dated log of everything we did and decided, and why. Start here to catch up |

## How to use these notes

- Read a concept note, then do the matching exercise. Predict the result before you run anything; a wrong prediction is the most useful thing that can happen.
- Each file ends with **Check yourself** questions. If you can answer them out loud without looking, you understand that file well enough to write the code and explain it in an interview.
- When something in the code doesn't match these notes, the code is the truth. Ask, and the notes get fixed.

## Progress log

| Week | Status | Walkthrough |
|---|---|---|
| 1: design doc, skeleton, leaky demo stack | **Done** 30 Nov: `week1_check.sh` passes 3/3 (after 3 fixes) | [01-week1-walkthrough.md](01-week1-walkthrough.md) |
| 2: canary, leak detector, trial state machine, timing | **Done** 6 Dec: 20 trials, P1 p95 18.3 s (< 21 s) | [09-timing-engine.md](09-timing-engine.md) |
| 3: paraphrases, P4/P5, attribution, statistics, S2, S3 | **Done** 19 Dec: 97.8% of leaks match the answer key, no false alarms | [10](10-paraphrases-and-attribution.md), [11](11-statistics.md), [12](12-correctness-tests.md) |
| 4: white-box adapters, reports, SLO exit codes, `ragtomb demo`, GitHub Action | **Done** 19 Dec: CI fails the leaky app and passes the fixed one | [13](13-reports-and-slos.md), [14](14-looking-inside-the-stores.md), [15](15-one-command-and-ci.md) |
| 5: launch targets, findings post, PyPI | **In progress** 2 Jan: three stacks built, measurements running | [16](16-real-stacks-and-leaks-across-documents.md) |
