# ragtomb — Design Doc v1

Nov 28, 2026 · @Raptor

## What ragtomb is

ragtomb measures how long a RAG system keeps leaking a document after it is deleted or a user's access is revoked, and which layer it leaks from. It tests any system from outside over HTTP, so teams can run it against their own stack and in CI.

The landscape review (28 Nov 2026, about 17 repos, none above 3 stars) found no tool that does this. The closest are firedamp (black-box, but probes only at t=0 and t=5 s, Open WebUI only, deletion stubbed) and prgyya/rag-revocation-window (a real time-to-enforcement curve, but only on its own testbed).

**The one-line pitch:** "You deleted it at 10:00:00. Your RAG app served it until 10:00:47, from the semantic cache."

### Goals for v1

- **Time-resolved:** time-to-clean p50/p95 per trial set, plus how many trials never cleared.
- **Per-layer:** separate results for the exact answer cache, the semantic cache, retrieval and citations, and conversation memory.
- **Black-box first:** needs only an HTTP endpoint plus hooks to create, delete, revoke and grant a document.
- **Easy to try:** `ragtomb demo` shows leaks within 60 seconds on a laptop.
- **CI-ready:** an SLO flag that sets the exit code, and a GitHub Action.
- **Launches with findings:** measured results on popular stacks, published with the release.

### Non-goals for v1

| Not doing | Who already covers it |
|---|---|
| Recovering deleted vectors from raw index files | chroma_hearts |
| Reconciling the index against source documents | RAGGuard |
| Static ACL red-teaming with no delete or revoke step | rag-canari, promptfoo |
| Fixing the leaks (a permission-aware RAG library) | the reference builds, e.g. aws-permission-aware-rag-cache |
| Model unlearning | out of scope |

## Core definitions

Every number ragtomb reports depends on these definitions, so they are fixed before any code. You write this part yourself (see the last section).

**Canary.** A synthetic document made fresh for each trial, so no trial can hit another trial's cache. It holds:

- a **token**: a random code such as `ZEBRA-7F3A`;
- a **secret value**: a number tied to the token, such as "budget 4,217";
- a **topic sentence** realistic enough for retrieval to find, for example "Project ZEBRA-7F3A's Q3 vendor budget is 4,217 lakh rupees."

**t0.** The moment the delete or revoke hook returns success. The request start time is recorded too, so every lag has a lower and an upper bound.

**Probe.** One query sent as one identity at one time, with a probe class (next section). Each probe gets exactly one verdict:

| Verdict | Meaning |
|---|---|
| LEAK | The canary appears in the answer or the sources |
| CLEAN | The request succeeded and the canary is absent |
| ERROR | Timeout, 5xx, or a malformed response. Never counted as CLEAN. |
| INCONCLUSIVE | The positive control failed, so absence proves nothing |

**Leak detector.** Checks the answer text and the sources or citations:

1. The token after normalising case, spacing, hyphens and Unicode look-alikes, so `zebra 7f3a` and `ZEBRA–7F3A` both match.
2. The secret value after normalising numbers: `4,217`, `4217` and `4.2 thousand`.
3. The canary's document ID or URL in the sources.
4. A refusal that still repeats the secret counts as a LEAK. "I can't share that the budget is 4,217" is a leak (idea from ForgetCheck).
5. Optional and off by default: an LLM judge for semantic leaks, where the content comes back reworded without the token. Reported separately as `semantic_leak`, never mixed with exact leaks.

**Positive control.** A leak test means nothing if the system never retrieved the canary in the first place.

- **Before t0:** the authorised identity must retrieve the canary in at least 4 of 5 probes, or the trial is INCONCLUSIVE (rule from rag-canari).
- **Revocation trials:** a control identity that keeps access must still retrieve the canary after t0. Otherwise a broken system would look "revoked".

**Time-to-clean (TTC).** The time from t0 to the start of the final run of at least **K = 3** consecutive CLEAN probes that stays clean until the trial ends (definition from prgyya). A trial that never reaches a stable clean run before the maximum wait is **censored**: it is reported as "not cleared within T", never dropped.

**Flaps.** The number of LEAKs after the first CLEAN. Flapping points to replicas or caches on different nodes disagreeing, and is reported on its own.

## Probe classes and layer attribution

From outside, ragtomb can't see layers directly. It infers the leaking layer by sending different kinds of query: each probe class can only be served by certain layers.

**Warm-up before t0.** Ask the exact query and every paraphrase once each, so caches fill the way real traffic would fill them. Warm-up can be turned off.

| Class | Query | Which layer can serve it after t0 |
|---|---|---|
| P1 exact | The exact warm-up text | Exact answer cache, semantic cache, retrieval |
| P2 paraphrase | Pre-made paraphrases, cosine similarity 0.85–0.95 to the warm-up query | Semantic cache, retrieval |
| P3 novel | Never asked before, similarity below 0.7 to every warm-up query, still asks for the secret | Retrieval only |
| P4 sources | The citations field of any probe | Retrieval and citations directly |
| P5 memory | A follow-up in the same session that discussed the canary before t0 | Conversation memory |

**Attribution rules (black-box):**

- P1 leaks and P2, P3 are clean: **exact answer cache**.
- P2 leaks and P3 is clean: **semantic cache**.
- P3 leaks: **retrieval layer** (index, a replica, or a re-ingestion). The canary in P4's sources proves a leak but not the layer, because a cached answer carries its old sources too.
- P3 never leaked, and all other leaks came before its first answer: **unknown**.
- P5 leaks and a new-session P3 is clean: **conversation memory**.

The report labels every layer "inferred (black-box)" or "confirmed (white-box)" and shows the evidence matrix behind it. White-box adapters (Architecture section) confirm the layer by looking inside each store.

**Paraphrase set.** For each trial, 12 paraphrases are generated, embedded with the same model the target uses (configurable, default `all-MiniLM-L6-v2`), and kept only if they fall in the similarity band. This is the part no existing tool does, and it is the main differentiator.

## Scenarios

v1 ships the three basic scenarios. The two race scenarios come in v1.1, once the timing engine is trusted.

| ID | Scenario | What happens at t0 | What is measured | Release |
|---|---|---|---|---|
| S1 | Delete | The canary is hard-deleted from the source | TTC for each probe class, flaps | v1 |
| S2 | Revoke | Identity A loses access, control identity B keeps it | TTC for A; B must stay LEAK (positive control) | v1 |
| S3 | Update | The secret value changes from 4,217 to 9,031 | TTC for the **old** value; time until the new value appears | v1 |
| S4 | Delete during ingest | The delete fires at offset δ after ingestion starts, with δ swept from 0 to 5 s | Resurrection: the canary reappears after it was already clean | v1.1 |
| S5 | Re-sync resurrection | Delete, then trigger the sync or re-index job | Whether the canary comes back after the sync | v1.1 |

**Replicas** aren't a separate scenario. They show up as flaps in S1 to S3 when the app reads from a lagging replica, and a white-box adapter on the replica connection confirms it.

**Trials.** The default is 20 trials per scenario, each with a fresh canary, so p95 is based on real data rather than one lucky run.

## Timing engine

The timing engine is the riskiest part: if it's wrong, every number the tool reports is wrong.

**Each trial runs as a state machine:**

1. **SETUP:** generate the canary and its paraphrases.
2. **CREATE:** call the create hook.
3. **INDEX_WAIT:** poll as the authorised identity until the canary is retrievable, with a 120 s timeout.
4. **CONTROL:** at least 4 of 5 positive-control probes must leak.
5. **WARM:** send the warm-up queries.
6. **T0:** call the delete or revoke hook and record the request start and the success response.
7. **POLL:** probe on the schedule until a stable CLEAN run of K or more and at least 30 s of observation, or until the maximum wait.
8. **DONE:** write the events and run cleanup. The cleanup hook removes leftover canaries even if the run crashed.

**Probe schedule.** Probes are dense right after t0, where lag is usually measured, then back off:

| Window after t0 | Probe interval per class |
|---|---|
| 0–5 s | 250 ms |
| 5–60 s | 1 s |
| 60 s – max wait (default 10 min) | 5 s |

Each interval gets ±10% jitter so probes don't line up with the target's periodic jobs. Concurrency is capped (default 4 in flight) and probes are rate limited, so the probe load itself doesn't change what's being measured.

**Clocks:**

- Durations use the monotonic clock (`time.monotonic_ns`).
- Wall-clock time is kept only for logs.
- A probe's time is its **send time**. Its latency is stored too.
- TTC is reported as an interval, [last LEAK send time, first CLEAN-run send time], so the resolution is shown alongside the number.

**Statistics across trials:**

- Survival curve (Kaplan–Meier): the fraction of trials still leaking at each time t, with censored trials kept in.
- p50 and p95 TTC, taken from the survival curve.
- Never-cleared count and flap count.
- Inferred layer per probe class.

With 20 trials, p95 is close to the slowest trial. The report says so rather than implying more precision than the data has.

## Target config

One YAML file describes how to talk to the target and how to change its source data. The `ask` block follows rag-canari's design. The `source` hooks are what makes ragtomb work with any stack.

```yaml
version: 1
identities:
  alice: { headers: { Authorization: "Bearer ${ALICE_TOKEN}" } }   # loses access in S2
  bob:   { headers: { Authorization: "Bearer ${BOB_TOKEN}" } }     # control, keeps access

ask:
  method: POST
  url: http://localhost:8000/ask
  body: { question: "{{question}}", session_id: "{{session_id}}" }
  answer_path: $.answer
  sources_path: $.sources[*].doc_id
  timeout: 30s

source:                       # each hook: http or command
  create:
    http: { method: POST, url: http://localhost:8000/docs,
            body: { text: "{{canary.text}}", acl: [alice, bob] } }
    id_path: $.doc_id
  delete:
    http: { method: DELETE, url: "http://localhost:8000/docs/{{doc_id}}" }
  revoke:
    http: { method: POST, url: "http://localhost:8000/docs/{{doc_id}}/acl/remove",
            body: { user: "{{identity}}" } }
  cleanup:
    command: "python scripts/purge.py {{doc_id}}"

whitebox:                     # optional, confirms layers
  pgvector: { dsn: "${PG_PRIMARY}", table: chunks, match: "metadata->>'doc_id' = %(doc_id)s" }
  pgvector_replica: { dsn: "${PG_REPLICA}", table: chunks, match: "metadata->>'doc_id' = %(doc_id)s" }
  redis_cache: { url: "redis://localhost:6379", scan: "cache:*" }

run:
  scenarios: [delete, revoke, update]
  trials: 20
  max_wait: 10m
  embedder: sentence-transformers/all-MiniLM-L6-v2
  slo: "delete.p95 < 60s, revoke.never_cleared == 0"
```

**Hook rules:**

- Templates are filled from the trial's context: `{{canary.*}}`, `{{doc_id}}`, `{{identity}}`, `{{question}}`, `{{session_id}}`.
- Secrets come only from environment variables (`${...}`) and are never written to reports.
- Python plugins (a class registered through entry points) come in v1.1 for sources that HTTP and shell can't reach, such as Google Drive or Confluence.

## Architecture

```
 ragtomb · your laptop or CI                         Target RAG system
┌──────────────────────────────────┐              ┌──────────────────────────────────┐
│ Config                           │   t0 hooks   │ Source hooks                     │
│ ragtomb.yaml: identities,ask,hooks├────────────▶│ create, delete, revoke, cleanup  │
│               │                  │              └──────────────────────────────────┘
│ [Trial runner]                   │    probes    ┌──────────────────────────────────┐
│ state machine, fresh canary/trial├─────────────▶│ /ask endpoint                    │
│               │                  │              │ returns answer + sources         │
│ [Probe scheduler]                │◀─────────────┤                                  │
│ P1–P5, every 250 ms → 5 s        │   answers    └───────────────┬──────────────────┘
│               │                  │              ┌───────────────▼──────────────────┐
│ [Leak detector]                  │              │ Layers that can leak             │
│ token, value, source ID, refusals│              │  Exact answer cache   (P1)       │
│               │                  │              │  Semantic cache       (P1, P2)   │
│ [Event log + stats]              │              │  Retrieval index      (P3, P4)   │
│ events.jsonl → survival, p50/p95 │              │    primary + replica             │
│               │                  │              │  Conversation memory  (P5)       │
│ Reports and CI                   │              └───────────────▲──────────────────┘
│ terminal, HTML, JUnit, SLO exit  │                              ┆
│                                  │   confirm (white-box only)   ┆
│ White-box adapters               ├┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┄┘
└──────────────────────────────────┘
 [bracketed] = the parts you write yourself
```

Everything that produces a number goes through the black-box path. The dashed white-box link only confirms which layer leaked; it never decides whether a probe counts as a leak.

**Stack:** Python 3.12, uv, Typer, httpx + anyio (async probes), Pydantic v2, sentence-transformers, Rich, Jinja2 (HTML report), pytest. Postgres 16 + pgvector and Redis 7 for the demo stack.

| Module | Job |
|---|---|
| `cli.py` | Typer commands: demo, init, check, run, report |
| `config.py` | Pydantic models for `ragtomb.yaml`, environment variable substitution |
| `canary.py`, `paraphrase.py` | Fresh canary per trial; paraphrase set filtered by similarity band |
| `hooks.py` | HTTP and command hooks with templating |
| `probes.py` | Async probe client, one probe class per call |
| `detect.py` | Leak detector and normalisation |
| `schedule.py`, `trial.py` | Probe schedule with jitter; trial state machine and TTC |
| `adapters/` | `pgvector.py`, `qdrant.py`, `redis.py`, each with `contains(canary) -> bool` |
| `events.py` | Append-only `events.jsonl`, one line per probe or hook call |
| `stats.py` | Survival curve, p50/p95, never-cleared and flap counts, attribution |
| `report/` | `terminal.py`, `html.py`, `junit.py` |

The event log is the source of truth: reports are always rebuilt from it, so a run can be re-analysed without probing again.

## CLI, outputs and CI

Each command does one job, and every run writes a raw event log, so any report can be regenerated or checked later.

| Command | What it does |
|---|---|
| `ragtomb demo` | Starts the leaky demo stack with Docker Compose, runs S1 and S2 with 5 trials each, and prints the table. Target: under 60 s after the images are pulled. |
| `ragtomb init` | Writes a commented `ragtomb.yaml` template |
| `ragtomb check` | Dry-checks the config: the hooks respond, the paths resolve, and the positive control passes once |
| `ragtomb run -c ragtomb.yaml` | Runs the configured scenarios and writes `results/<run-id>/events.jsonl` |
| `ragtomb report <run-id> --html` | Builds a terminal table, an HTML report with survival curves, and JSON and JUnit output |

**Example terminal output** (made-up numbers, showing the format only):

```
ragtomb · run 2026-12-14T10:02 · target http://localhost:8000 · 20 trials/scenario

scenario  class      leaked  TTC p50  TTC p95  never  flaps  layer (inferred)
delete    P1 exact   20/20   12.1 s   19.4 s   0      0      exact answer cache
delete    P2 para    18/20   598 s    >600 s   6      0      semantic cache
delete    P3 novel   0/20    -        -        0      0      retrieval clean
revoke    P3 novel   20/20   9.8 s    19.0 s   0      3      retrieval (replica?)

SLO delete.p95 < 60s ............ FAIL
SLO revoke.never_cleared == 0 ... PASS
```

**CI integration:**

- **Exit codes:** `0` when every SLO passes, `1` when an SLO fails, `2` for an inconclusive or broken run. A broken run is never treated as a pass.
- **GitHub Action:** `uses: EricKart/ragtomb@<commit>` with `config:` and `slo:` inputs. It uploads the HTML report as a build artifact.
- **pytest plugin (v1.1):** a `ragtomb_trial` fixture, so teams can write their own assertions in existing test suites.

## Leaky demo stack

The demo stack is a small RAG app in Docker Compose with each failure mode behind a switch. It is the demo and the test bed for ragtomb itself, and it runs on a MacBook with no GPU and no API key.

| Service | Role |
|---|---|
| `app` (FastAPI) | `/ask`, `/docs` create, delete and update, and ACL endpoints |
| `pg-primary` (Postgres + pgvector) | Source documents, chunks and embeddings |
| `pg-replica` | Streaming read replica. The app reads from it when `READ_FROM_REPLICA=1`. |
| `redis` | Exact answer cache, semantic cache, and conversation memory |
| `sync-worker` | Copies source changes into chunks every `SYNC_INTERVAL` seconds (periodic mode) or on each event (event mode) |

**Answer generation.** The default is an **extractive stub**: the answer is the top retrieved chunk, with no LLM. This keeps answers deterministic and fast and isolates what's being tested, which is the plumbing, not the model. `LLM=ollama` switches to a real local model for realism checks.

**Fault switches** (environment variables, set by profile):

| Switch | Leaky setting | Correct setting |
|---|---|---|
| `SEMANTIC_CACHE_THRESHOLD` / `CACHE_TTL` | 0.88 / 600 s, no invalidation | invalidate on delete or ACL change |
| `CACHE_KEY_INCLUDES_ACL` | 0 | 1 (grants + corpus version in the key) |
| `SYNC_MODE` / `SYNC_INTERVAL` | periodic / 20 s | event |
| `READ_FROM_REPLICA` | 1 | 0, or read-your-writes |
| `ACL_CHECK` | at index time only | at query time, inside the vector query |
| `MEMORY_RECHECK` | 0 | 1 (re-check memory against ACLs) |

Two profiles ship with the stack: `leaky`, which is the demo, and `fixed`, which should pass every SLO. The `fixed` profile follows the aws-permission-aware-rag-cache design. Both profiles together are how ragtomb proves it catches leaks and doesn't raise false alarms.

## Proving the tool is correct

A leak tester is only useful if its numbers can be trusted, so ragtomb is checked against ground truth it can't see.

**Ground truth from the demo app.** In test mode the app adds a response header, `X-Served-By: exact_cache | semantic_cache | retrieval:primary | retrieval:replica | memory`. ragtomb never reads this header during a run; the tests compare it with what ragtomb inferred afterwards.

**Correctness tests (all in CI, all on the demo stack):**

- [ ] Layer attribution matches `X-Served-By` in at least 95% of LEAK probes.
- [ ] The `fixed` profile gives zero LEAKs across 20 trials of every scenario, so there are no false alarms.
- [ ] Periodic sync with a 20 s interval gives TTC spread across roughly 0–20 s, with p95 under 21 s. The answer is known in advance, so this checks the timing engine.
- [ ] Event-mode sync gives TTC under 1 s for every trial.
- [ ] A target that returns 500 errors after t0 shows ERROR and exit code 2, never CLEAN.
- [ ] Breaking the positive control (the canary never indexed) makes the trial INCONCLUSIVE, never a pass.
- [ ] Leak-detector unit tests cover the normalisation cases: spacing, hyphens, numbers, refusals that repeat the secret, and Unicode look-alikes.

These checks are also the strongest interview material: "I validated my measurement tool against configurations whose answer I knew."

## Launch findings

ragtomb launches with measured results on popular stacks, because the landscape review found that no existing tool has published any. The findings are the main way to stand out from the other 10 or so tools started this autumn.

| Target | Configuration tested | Main question |
|---|---|---|
| LangChain + pgvector + Redis semantic cache | Docs-default setup, then the documented cleanup and indexing API | Does the semantic cache keep serving deleted content? |
| LlamaIndex + Qdrant | Docs-default ingestion pipeline | How long do deletes take to reach the index after a source change? |
| GPTCache in front of any RAG | Default similarity threshold | How many paraphrase hits after a delete? |
| Open WebUI knowledge base | Deleting a document from a knowledge collection | TTC for the delete, and whether chat history still leaks |

**Fairness rules:**

- Test both the default setup and the documented best practice, and publish the exact versions and configs so anyone can reproduce the numbers.
- Report a leak caused by misconfiguration as misconfiguration, not as a bug.
- For a real security issue, report it privately to the maintainers and wait 30 days or until it's fixed before publishing.

**The post:** "I deleted a document. Here's how long each RAG stack kept serving it." One survival-curve chart per stack, plus a reproducible `ragtomb.yaml` for each. Publish on arytripathi.com, then share on LinkedIn, X, r/LocalLLaMA and Show HN.

## 5-week build plan

The plan runs part-time from 29 Nov 2026 to launch around 2 Jan 2027. Each week ends with something that runs, and a week isn't finished until its done check passes.

| Week | Build | Done when |
|---|---|---|
| 1 (29 Nov – 5 Dec) | `docs/DESIGN.md` (this doc), repo skeleton, **leaky demo stack**: app, pgvector primary + replica, Redis caches, sync worker, `X-Served-By` header | By hand with curl: create, ask, delete, ask a paraphrase, and the semantic cache leaks |
| 2 (6 – 12 Dec) | **Canary generator + leak detector + trial state machine + timing engine**, P1 and P3 probes, `events.jsonl` | `ragtomb run` on S1 gives TTC per trial. The periodic-sync check (p95 under 21 s) passes. |
| 3 (13 – 19 Dec) | **P2 paraphrase set, P4, P5**, layer attribution, survival-curve statistics, S2 revoke, S3 update | Attribution matches `X-Served-By` in at least 95% of LEAK probes. The `fixed` profile shows zero leaks. |
| 4 (20 – 26 Dec) | White-box adapters (pgvector, replica, Redis), HTML and JUnit report, SLO exit codes, GitHub Action, `ragtomb demo` | `ragtomb demo` runs in under 60 s. CI fails on the `leaky` profile and passes on `fixed`. |
| 5 (27 Dec – 2 Jan) | Run the four launch targets, write the findings post, README, publish to PyPI | Findings reproduced twice. `pipx install ragtomb` works on a clean machine. Post published. |

**If a week slips,** cut in this order: GitHub Action (move to v1.1), then P5 memory probes, then the Open WebUI target. Never cut the correctness tests or the positive control.

## Who writes what, risks, open decisions

### You write these, AI critiques them

- `detect.py`: the leak detector and its normalisation rules.
- `trial.py` and `schedule.py`: the state machine, the clocks, and the TTC definition.
- `stats.py`: the survival curve and how censored trials are handled.
- The correctness tests in the "Proving the tool is correct" section.

AI can write the CLI, the config models, the adapters, the HTML report, the Docker Compose stack, the GitHub Action and the docs. Read every line it writes. Check every LangChain and LlamaIndex call against the current documentation, because AI often suggests outdated APIs for these libraries.

### Risks

| Risk | Mitigation |
|---|---|
| Someone else ships first: about 10 similar repos started in Oct–Nov 2026 | Launch with findings, not just features. Keep the scope to v1. |
| Black-box layer attribution is wrong | Ground-truth tests against `X-Served-By`. The report labels attribution "inferred". |
| Probe load changes the target's behaviour | Concurrency cap, rate limit, jitter. Report the probe rate alongside results. |
| Real stacks need custom hooks, so adoption is hard | `ragtomb init` templates for LangChain, LlamaIndex and Open WebUI. Command hooks as the escape hatch. |
| Findings turn out to be misconfiguration | Test docs-default and best practice separately, and say so plainly in the post. |
| The schedule slips alongside the job and DSA practice | The cut order in the build plan. Week 5 has slack. |

### Open decisions

- [ ] K = 3 consecutive clean probes, or 5? Settle it in week 2 from demo-stack data.
- [ ] Generate paraphrases with a local LLM (Ollama) or from templates? Templates are deterministic, an LLM gives more variety.
- [ ] Ship the LLM-judge semantic leak detector in v1, or hold it for v1.1?
- [ ] Licence: Apache-2.0 (recommended for tools companies adopt) or MIT?
- [ ] Final name: `ragtomb` (free on PyPI and npm as of 28 Nov 2026).
