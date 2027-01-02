# Project journal

A dated log of what we did, what we decided, and why. The numbered notes teach concepts; this file is the story. If you only have five minutes before an interview, read this.

Newest entries at the bottom. Each entry: **what happened → what we decided → why**.

---

## 28 Nov 2026 · Research and design

- **Landscape review** of about 17 repos (none above 3 stars). Nothing measured *how long* a RAG app keeps leaking after a delete or revoke, *per layer*, against *any* stack. The closest were firedamp (probes only at t=0 and t=5 s, Open WebUI only) and prgyya/rag-revocation-window (a real time curve, but only on its own testbed).
- **Design doc v1** written: [docs/DESIGN.md](../docs/DESIGN.md). Key choices:
  - *Black-box first.* ragtomb only talks HTTP plus hooks, so it works on anyone's stack. That's the product.
  - *You write the measurement core* (`detect.py`, `schedule.py`, `trial.py`, `stats.py`, the correctness tests), and the AI writes plumbing and reviews. Why: those modules decide whether every number is right, and they're what you explain in interviews.
  - *Build a deliberately leaky demo app* to test ragtomb against a known answer, like testing a thermometer in water of known temperature.

## 28 Nov · Week 1 built

- Repo skeleton, config models, CLI shell, and the leaky demo stack (FastAPI app, Postgres primary + replica, Redis caches, sync worker, a fault switch for each leak). See [01](01-week1-walkthrough.md).
- Docker wasn't running, so the done check couldn't run yet.

## 30 Nov · Week 1 done check, and the first real lessons

Running the check for real exposed three bugs. Each became a lesson ([01](01-week1-walkthrough.md)):

1. **Script exited 141**: a shell pipe (`tr | head`) died of SIGPIPE under `pipefail`.
2. **Retrieval floor too low**: an unrelated doc scored 0.354, passed `MIN_SCORE=0.35`, and its wrong answer was cached forever. *Decision:* we measured the gap (off-topic ≤ 0.38, canary ≥ 0.65) and set the floor to 0.5. *Lesson:* pick thresholds from data, not guesses.
3. **Runs contaminated each other**: an old canary, and the old canary's cached answer, were served for a new canary's question.

Then the AI-side plumbing for week 2 (canary, hooks, probes, events), tested live. Four findings ([06](06-week2-plumbing-and-findings.md)):

| # | Finding | Status |
|---|---|---|
| 1 | Questions that differ only in a random token embed at 0.91–0.97, so trials hit each other's semantic-cache entries | Fixed: varied wording + `CanaryFactory` similarity guard |
| 2 | Some P3 questions could never retrieve their canary | Fixed: static ≥ 0.55 check against the canary text |
| 3 | A P3 question gets cached after its first leak, so later P3 probes measure the cache | **Your decision** in `trial.py` |
| 4 | INDEX_WAIT phase-locks the delete to the sync cycle, so TTC clusters instead of spreading | **Your decision**: random wait before t0? |

Also added the `sync-only` demo profile (caches off), because the week 2 timing check can't be done with caches on.

## 1 Dec · Committing and branching

- *Decision:* one branch per chunk of work, small commits with conventional prefixes (`feat:`, `fix:`, `docs:`, `chore:`), and PRs into `main`. Each commit passes the tests on its own.
- History was rebuilt into 11 focused commits on two stacked branches: `week1-done-check` (4) → `week2-plumbing` (7). PRs #1 and #2.
- **Mistake to learn from:** PR #2 was based on `week1-done-check`. After #1 merged, #2's base wasn't switched to `main`, so #2 merged into the old branch and `main` never got week 2. *Fix:* PR #3 (`week1-done-check` → `main`). *Lesson:* with stacked PRs, retarget the next PR to `main` before merging it (or use squash-free merges in order and check `main` afterwards).
- Added `ragtomb check`: a live preflight that creates one test canary, asks as each identity, waits until it's retrievable, then cleans up.

## 3 Dec · Is it still unique?

A new search found more related work than the original 17 repos. Details in [07](07-landscape-and-positioning.md). In short:

- *Afterimage* already does Kaplan–Meier survival curves of leak lifetime, so "time-resolved" alone is **no longer unique**.
- But every related project tests **its own** testbed or simulation. Nobody points a tool at *your* RAG endpoint, attributes the layer black-box with paraphrase probes, and ships it with CI and published findings.
- *Decision:* keep the scope. Protect week 3 (P2 paraphrases + attribution) and week 5 (findings) above everything. Cite related work openly.

## 3–6 Dec · Sharing context and LinkedIn

- Claude Code memory is per folder, so other folders can't see this project. Options: `/add-dir <folder>`, write a brief into the other folder, or `@path` imports in that folder's `CLAUDE.md`.
- Post-worthy findings (all measured, see 06): cross-trial cache collisions, invalidate-then-refill from a stale index, a weak relevance floor plus caching = permanent wrong answers, and phase-lock bias in timing tests. Plan: post them as *teasers*, without naming the tool before launch.

## 6 Dec · Week 2 begins: your modules

- PR #3 opened to put week 2 onto `main`.
- Plan for the week: `detect.py` (Sun–Mon) → settle findings 3 and 4, then `schedule.py` (Tue) → `trial.py` (Wed–Thu) → AI wires `ragtomb run`, and you run 20 trials on `sync-only` (Fri–Sat).

## 6 Dec · PRs merged, `detect.py` written

- PRs #3 and #4 merged as EricKart. `main` now has weeks 1 and 2 and the journal.
- **You asked the AI to go ahead with the next step**, so the AI wrote `detect.py` (originally reserved for you) with 72 unit tests. Every decision is explained in [08](08-the-leak-detector.md). `schedule.py` and `trial.py` stay yours unless you say otherwise.
- Decisions: the secret alone counts as a leak (LLMs drop the token), so canary secrets no longer look like years. S3 counts only the *old* secret. ERROR is checked before anything else.
- **Finding 5:** live, P3 was served by the semantic cache. Several P3 templates were 0.86–0.92 similar to the exact question and only worked because the embedder filter removed them. Without an embedder, P3 would silently test the cache. *Fix:* templates chosen by measurement, naming the unit and not the attribute; all are now < 0.70 even without the filter. Live after the fix: P1 LEAK from `exact_cache`, P3 CLEAN via retrieval. Layer attribution works from outside.

## 6 Dec (later) · Timing engine, `ragtomb run`, and the week 2 done check

- You said "keep working", so the AI also wrote `schedule.py` and `trial.py` and wired up `ragtomb run`. The decisions are in [09](09-timing-engine.md): K = 3, a random DWELL of [0, 30 s] before t0 (finding 4), and P3 questions retired after a leak (finding 3).
- PR #5 was reviewed before merging. The review found a **crash** on Unicode digits with no decimal value, and a **gap against the design** (token not checked in sources). Both were fixed with regression tests ([08](08-the-leak-detector.md)).
- **Push policy:** real commit dates only, one PR per module from a fresh branch off `main`, merged in order (PRs #6–#8). No backdating, so the history stays honest for interviews.
- **Week 2 done check: PASSED.** 20 delete trials on the `sync-only` profile (20 s periodic sync, caches off):

  | | min | p50 | p95 | max |
  |---|---|---|---|---|
  | P1 TTC | 4.0 s | 12.3 s | **18.3 s** (< 21 s ✅) | 20.0 s |

  TTC spread over the whole 20 s cycle, as expected. Nice evidence for the DWELL: trial #7 drew a dwell of only 0.2 s and got the full-cycle TTC of 20.01 s, the phase-lock effect in a single trial.
- **Known limit:** P3 was INCONCLUSIVE in all 20 trials. Each canary has only 1–2 P3 questions, and a stale index burns both within half a second. Week 3 needs a bigger P3 pool.

---

## 6–8 Dec · Week 3 part 1: question pools, revoke/update, which layer leaked

- You said "start working on what's next", so the AI built week 3's probe side. Full explanation, with questions, in [10](10-paraphrases-and-attribution.md).
- **The rule that shaped everything:** *a question can only test a layer until it has leaked once*, because a leaking answer may be written into the caches. So P2 and P3 now come from **pools** (12 P2 and 14–16 P3 per canary, picked with the target's embedder) and questions are **retired** after a leak.
- **Finding 6, design change:** DESIGN.md said to warm the paraphrases. But a warmed paraphrase sits in the *exact* cache, so P2 would just repeat P1. P2 is now never asked before t0. The P2 band was widened to 0.85–0.995 because real paraphrases measured 0.87–0.99.
- **Finding 7, two traps:** (a) *invalidate-then-refill*: a cache that's invalidated on delete gets refilled from a stale index on the next miss. (b) *the send-time race*: deciding "was retrieval already clean?" when a P2 response *arrived* let a slow response see a newer P3 verdict. Fixed by judging at *send* time.
- **Attribution bug caught by a test:** P1 came out "exact or semantic cache" in a test with only an exact cache. A P2 leak that *retrieval* had served was being read as semantic-cache evidence. Fix: a P2 leak counts only if retrieval was clean when it was sent.
- **Live validation, all three demo profiles:**

  | Profile | P1 | P2 | P3 | Control B (revoke) |
  |---|---|---|---|---|
  | leaky | never cleared, `exact_or_semantic_cache` | never cleared, `semantic_cache` | ~20 s, `retrieval` | 30/30 |
  | sync-only | 17–19 s, `retrieval` | ~19 s, `retrieval` | ~20 s, `retrieval` | 16/16 |
  | fixed | clean from first probe | clean | clean | 10/10 |

  Delete, revoke and update all ran. Update showed the new value at the same moment the old one disappeared (no "neither" window in the demo).
- Still open in week 3: `stats.py` (Kaplan–Meier), correctness tests against `X-Served-By`, P5 memory probes. The first two are yours unless you hand them over.

---

## 8 Dec · One-page handbook, attribution EricKart only

- You asked for one HTML page covering the whole project so you can learn and run everything on your own: [ragtomb-handbook.html](ragtomb-handbook.html). Open it in a browser. It covers the problem, the words you need, the architecture, the demo stack, the trial, the probes, the detector, TTC, attribution, every module, every test, the event log, the seven findings, the results, the git history, the landscape, a setup/use/test guide, experiments, troubleshooting, what's left, the open decisions and interview questions.
- **Decision:** commits and PRs now carry only EricKart (no Co-Authored-By trailer, no "Generated with" footer). Earlier merged commits are left as they are; rewriting `main`'s history would break every PR link.

---

## 16 Dec · The handbook becomes an interactive bible, and a new limitation

- You asked for deeper concepts, animation and a light/dark switch. [ragtomb-handbook.html](ragtomb-handbook.html) was rewritten: 23 chapters, 9 labs, quizzes, flashcards, saved progress, and a light/dark/system theme. It still works offline as one file.
- The detector, TTC and attribution labs are JavaScript copies of the Python. They were compared with the real code on 11,000 random cases: 0 differences.
- Every experiment in the guide was run live, and that corrected one answer. **New limitation:** with reads split 50/50 between the primary and a replica that is 10 s behind, all 4 trials were INCONCLUSIVE (positive control 1-3 of 5). INDEX_WAIT accepts one lucky hit, then CONTROL lands on the stale replica. Proposed fix, not built: require several hits in a row.
- Also measured: `CACHE_INVALIDATE=1` alone doesn't help. The stale index refills the cache, and P1 never cleared in 45 s.

## 16 Dec (later) · Slow replicas can be measured (findings 8 and 9)

- The limitation above is fixed. A new **SETTLE** state waits until the canary is found steadily: 8 exact hits in a row, then 4 novel questions no cache can answer. See [09](09-timing-engine.md).
- **Finding 8** was worse than "INCONCLUSIVE": with caches on, trials passed and P3 could report a *false clean*, because the document had not reached the replica yet.
- **Finding 9**, found by running the fix live: with no caches at all, leaks were blamed on caches, because one lucky P3 CLEAN counted as proof. See [10](10-paraphrases-and-attribution.md).
- **A leftover canary** from a run killed on 6 Dec was still in the demo and had contaminated some of the replica experiments, including the 4-trial result above. It was deleted and everything was measured again. Trials now name a leftover canary when it blocks them.
- **Live, 19 trials, all completed:** slow replica with caches 6/6, without caches 6/6 (P3 cleared in 10–31 s, never blamed on a cache), sync-only 3/3 `retrieval`, fixed 2/2 clean, leaky 2/2 cache labels.
- **New known limit:** one failed request late in a trial breaks the clean run and can inflate TTC (28 s reported, last leak at 9 s). Tests: 161 → 174.

## 18 Dec · Conversation memory (P5), sources (P4), and two more findings

- **P5** asks follow-ups in chats opened before the delete. Its questions are as new to the caches as P3's, so the chat is the only difference: a *matched control*. See [10](10-paraphrases-and-attribution.md).
- **P4** counts leaks visible only in the citations. DESIGN.md's rule "canary in the sources = retrieval leaked" is wrong, because cached answers carry their old sources too.
- **Live:** 20/20 trials completed on four setups, and every label matched the demo's ground truth. With only the memory fault on, P1–P3 were clean by 14 s and P5 alone showed that the chat never forgets.
- **Finding 10, the most important one so far:** every question names the canary, so an LLM saying "I have no information about ZEBRA-7F3A" was judged a LEAK. On a real app that would have ruined every result. The demo's bare "I don't know." hid it. See [08](08-the-leak-detector.md).
- **Finding 11:** the stale index could use up every P5 question before memory could be tested. The last two are now held back.
- **New known gap:** if an index lags for about a minute or more, P3 runs out of questions (12 last about 47 s), so no layer can be named. Fix before testing real stacks in week 5.
- Tests: 174 → 194.

## 18–19 Dec · Statistics, the answer key, and the end of week 3

- `stats.py` and the correctness tests are done (PRs #25–#28, each reviewed before merging).
- **`stats.py`** ([11](11-statistics.md)): Kaplan–Meier, so a trial that never clears counts as "longer than we watched". The review caught trials that ran out of questions while leaking being dropped, which hid the slowest ones.
- **Correctness tests** ([12](12-correctness-tests.md)): 97.8% of leaks match the demo's header (95% needed), 84 of 84 labels are right, 0 false alarms in 60 trials, and a 20 s sync gives p95 16.4 s.
- **Finding 12:** two trials in a row on the same topic, and the old document answered for the new one. It came from a failed test whose limit we did *not* loosen.
- **Finding 13:** our HTTP client and the server both hung up after 5 s. That race is the likely cause of the "28 s instead of 9 s" result of 16 Dec.
- **New known gap:** an app that caches "I don't know" would make every trial inconclusive. Check GPTCache before week 5.
- Tests: 194 → 223, plus 5 opt-in tests against the demo.

## 19 Dec · Two gaps closed, and week 4 starts

- **Slow indexes:** a bigger P3 pool, and its last questions are spread over the rest of the trial. P3 cleared at 85.3 s and 85.7 s, with 8 of 8 labels right (2 trials). It still had questions left, so the stretching itself is only tested in simulation.
- **Finding 14, cached misses:** asking "is it there yet?" too early could make the app remember "I don't know". Waiting now uses separate questions. 3 of 3 trials completed, the behaviour was detected each time, and 12 of 12 labels were right.
- Regression check on the leaky app: 6 of 6 trials completed, 24 of 24 labels right, 97.3% of leaks match the header (708 of 728).
- *Considered and dropped:* only stretching the gaps, with the old pool. It would have made the common 20 s sync coarser, so the pool grew first.
- **Reports and SLOs** ([13](13-reports-and-slos.md)): `ragtomb report` builds HTML, JSON and JUnit from the log, and `--slo` sets exit code 1. Live, with one trial per scenario: the leaky app exits 1, the fixed app exits 0.
- **Decision:** an SLO has three answers. "Still leaking when we stopped at 45 s" doesn't decide `p95 < 60s`, so it exits 2, not 0.
- **Decision:** a broken SLO (1) beats an inconclusive trial (2), because the leak was still measured.
- Tests: 223 → 266, plus 7 opt-in tests against the demo.

## 19 Dec (later) · Week 4 is done

- **`ragtomb demo`** ([15](15-one-command-and-ci.md)): ten trials on the leaky app with one command. 39 to 58 s on one Mac, up to 110 s when started again right after a run. Not timed on Linux or on a slower laptop.
- **Looking inside the stores** ([14](14-looking-inside-the-stores.md)): Postgres and Redis are read during a trial, to confirm or contradict the inferred layer. In 30 demo trials: 109 labels confirmed, 7 can't be judged, 1 contradicted.
- **Finding 15:** the contradicted label was wrong. With no evidence about retrieval yet, the code had fallen back to `retrieval`. It now says `unknown`. Of 1,484 recorded labels, 4 changed.
- **GitHub Action and CI:** the first run on GitHub gave exit code 1 on the leaky app and 0 on the fixed one, with one trial per scenario. Tests pass there on Python 3.12 and 3.14. This was the week 4 target.
- **Fixed on the way:** with ten trials at once, an answer from another trial's document was read as a slow replica, and some trials gave up.
- **Found in review:** a password typed straight into a store address would have been written to the event log. It is now hidden.
- *Left for week 5:* a Qdrant adapter, together with the LlamaIndex + Qdrant setup.
- Tests: 266 → 299.

## 1–2 Jan 2027 · Week 5: real stacks

- **Three test stacks** in `targets/` ([16](16-real-stacks-and-leaks-across-documents.md)): LangChain with pgvector and a Redis semantic cache, LlamaIndex syncing a folder into Qdrant, and GPTCache. Versions are pinned, and every stack has its default setting plus the documented alternatives. All of them use a stand-in model that only repeats its prompt, so any secret in an answer came from a layer, not from the model.
- **Measured before any run:** on the prompts LangChain really builds, questions about two *different* projects are 0.05–0.10 apart. The default cache distance is 0.2, so almost any two questions count as the same.
- **Finding 16, leaks that name no source:** LangChain's cache stores only the text, and the sources come from live retrieval. If the sources named the document before the change but a leaking answer doesn't, retrieval didn't supply it. P3 leaks like that point to `semantic_cache`, and P5 says `memory_or_semantic_cache` unless P3 was seen clean.
- **Adapters:** Qdrant added; Redis now reads JSON documents too.
- **Docker Desktop overloaded and stopped** during the first LangChain runs. Health checks every 1–2 s were part of the load. *Decision:* slow health checks (every 30 s, fast only while starting), one setting at a time, and a guard that waits while Docker is slow. The first results were kept as drafts, not published.
- **Finding 17, the app answered with a different document:** after trial 0 on LangChain's default cache, every trial looked clean at 0.00 s. The raw answers showed why: questions about ZEBRA got OTTER's secret, and OTTER had been deleted a trial earlier. The cache matched the new prompt to the nearest stored one. ragtomb had scored these answers CLEAN because they didn't contain ZEBRA's canary. *Decision:* after t0, an answer carrying another canary is `INCONCLUSIVE` (masked). A class that ends masked is "inconclusive", not "never cleared", and the report flags the leak across documents. *Why:* an answer about something else says nothing about this document, and it's a worse leak than the one being measured. The three LangChain settings already measured were set aside and everything restarted on the fixed code.
- Tests: 299 → 313, plus 7 opt-in.

---

## Where we are vs the whole project

| Part | Status (2 Jan) |
|---|---|
| Design doc, demo stack, week 1 check | ✅ done |
| Config, CLI shell, canary, hooks, probes, events, `check` | ✅ done (~1,070 lines of code, 36 tests) |
| `detect.py` | ✅ done, 72 tests |
| `schedule.py`, `trial.py` | ✅ done; week 2 check passed |
| `ragtomb run` (delete, revoke, update) | ✅ done |
| P2/P3 pools, attribution, S2 revoke, S3 update | ✅ done, live-checked on 3 profiles |
| SETTLE and flapping-safe attribution (slow replicas) | ✅ done, 19 live trials |
| P4, P5 memory probes | ✅ done, 26 live trials |
| P3 for slow indexes (a minute or more) | ✅ done |
| `stats.py` (survival curve, p50/p95) | ✅ done |
| Correctness tests vs `X-Served-By` | ✅ done, 97.8% |
| Apps that cache "I don't know" | ✅ done |
| HTML, JSON and JUnit reports, SLO exit codes | ✅ done |
| `ragtomb demo` | ✅ done, about a minute |
| White-box adapters (Postgres, Redis, Qdrant) | ✅ done |
| GitHub Action, and CI on the demo app | ✅ done |
| Answers from another document (finding 17) | ✅ done |
| Three real stacks built (LangChain, LlamaIndex, GPTCache) | ✅ done; measurements running |
| Open WebUI stack | ⬜ week 5 |
| Findings post, README, PyPI, licence | ⬜ week 5 |

Weeks 1–4 are done. Week 5 is in progress: three stacks are being measured, then Open WebUI, the findings post and PyPI.
