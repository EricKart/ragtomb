# ragtomb

**You deleted the document. How long does your AI app keep quoting it?**

When a company deletes a file or removes someone's access, its RAG assistant can go on answering from that file. The copies live in caches, search indexes and read replicas that nobody told. ragtomb measures how long that lasts, in seconds, and names the layer responsible.

It tests an app from the outside, over HTTP. It needs the address where you ask questions, plus a way to create, delete and change access to a test document.

`Python 3.12` · `299 tests` · `FastAPI` · `Postgres + pgvector` · `Redis` · `Docker`

> **Status:** in progress. Delete, revoke and update tests work today, and so do reports and the GitHub Action. Tests on popular RAG stacks are [not built yet](#status).

## What it finds

The repo includes a small RAG app that leaks on purpose. Each fault has a switch, so the right answer is known before ragtomb looks for it. These are live runs against three versions of that app, with three delete and three revoke trials each, watched for 60 seconds:

| Version of the app | Same question again | Question reworded | New question | Layer ragtomb named |
|---|---|---|---|---|
| **Leaky**: caches never cleared, index synced every 20 s | Still leaking at 60 s | Still leaking at 60 s | Clean after 8-20 s | Cache, then search index |
| **Slow sync**: no caches, index synced every 20 s | Clean after 3-19 s | Clean after 4-19 s | Clean after 4-20 s | Search index |
| **Fixed**: caches cleared, index updated at once | No leak | No leak | No leak | None |

The leaky app shows why testing once is not enough. After 20 seconds a new question looks clean, while the old question still returns the deleted text from the cache.

A longer run checked the timing. With an index that syncs every 20 seconds, leaks should last between 0 and 20 seconds. Over 20 delete trials, ragtomb measured 4.0 to 20.0 seconds, with a median of 12.3.

## How it works

```mermaid
flowchart LR
  A[Create a test document<br/>with a unique secret] --> B[Wait until the app<br/>finds it reliably]
  B --> C[Delete it or<br/>revoke access]
  C --> D[Keep asking<br/>in four ways]
  D --> E{Secret in<br/>the answer?}
  E -->|yes| D
  E -->|3 clean answers in a row,<br/>and still clean at the end| F[Time to clean<br/>+ layer]
```

ragtomb cannot see inside the app, so it works out the layer from *which* questions still leak:

| Question | What can still answer it after the delete |
|---|---|
| The same question again | Exact-match cache, semantic cache or search index |
| The question reworded | Semantic cache or search index |
| A question never asked before | Search index only |
| A new question in a chat that discussed the document earlier | Chat memory or search index |

If the reworded question leaks but the new one is clean, the semantic cache is to blame.

## What makes the numbers hard to get right

Most of the work is avoiding false results:

- **An error is never counted as clean.** A crashed app would otherwise look perfectly safe.
- **The app must find the document first.** If it never could, "not found" after the delete proves nothing. In revoke tests, a second user who keeps access must still see it.
- **A leaked question is retired.** Its answer may now be cached, so asking again would test the cache instead of the index.
- **The delete happens at a random moment.** Otherwise it lines up with the app's sync schedule and every trial gives the same misleading time.
- **The secret is found even when reworded.** `4,217`, `4217` and `4.2 thousand` all count, and so does a refusal that repeats the number.

## Try it

Needs Docker and [uv](https://docs.astral.sh/uv/). No GPU or API key.

```bash
git clone https://github.com/EricKart/ragtomb.git && cd ragtomb
uv sync --extra embed --extra whitebox
uv run ragtomb demo
```

This starts the leaky app, deletes five documents, revokes access to five more and shows what the app still says about them. It takes about a minute on a recent laptop. The first run takes longer, because it downloads images and a small language model. Everything runs on your own machine and is removed at the end.

### The full test, step by step

```bash
# start the app that leaks on purpose (uses ports 8000, 5432, 5433 and 6379)
docker compose -f demo/docker-compose.yml --env-file demo/profiles/leaky.env up -d --build --wait

uv run ragtomb check -c examples/demo.ragtomb.yaml
uv run ragtomb run -c examples/demo.ragtomb.yaml --trials 1 --max-wait 75s
uv run ragtomb report --html      # charts and evidence for that run
```

This runs one delete, one revoke and one update trial, which takes about 6 minutes. To try another version, remove the app and start it again with `sync-only.env` or `fixed.env`:

```bash
docker compose -f demo/docker-compose.yml down -v
```

The demo is built to leak and has no real login. Run it only on your own machine.

## Use it on your own app

```bash
uv run ragtomb init        # writes a commented ragtomb.yaml
uv run ragtomb check       # tries one test document from start to finish
uv run ragtomb run
```

Fill in how to ask a question, and how to create, delete and revoke a document. Keys and passwords come from environment variables. Use a test environment: ragtomb creates and deletes documents and sends many questions.

If you can give it read access to your Postgres and Redis, add them under `whitebox` in the config. ragtomb then looks inside and reports whether the layer it named is confirmed.

So far it has only been run against the demo app.

## Use it in CI

Set limits. The exit code is 1 if a limit is broken, 2 if something could not be measured, 0 if all is well:

```bash
uv run ragtomb run --slo "delete.p95 < 60s, revoke.never_cleared == 0"
uv run ragtomb report --junit --html
```

Or use the GitHub Action, after the step that starts your app:

```yaml
- uses: EricKart/ragtomb@<commit>
  with:
    config: ragtomb.yaml
    slo: "delete.p95 < 60s, revoke.never_cleared == 0"
    trials: "5"
```

It puts the results on the summary page and uploads the HTML report, also when the build fails. The report contains your app's answers, and on a public repo any signed-in user can download it, so use a test app with invented data.

This repo [runs the same Action](.github/workflows/ci.yml) on its demo app: the leaky version must fail, the fixed one must pass.

## Status

| Part | State |
|---|---|
| Delete, revoke and update tests | Working |
| Naming the layer from outside | Working; matches the demo's own record for 97.8% of leaks |
| Apps that read from a slow replica | Working |
| Conversation memory leaks, for apps that accept a session ID | Working |
| Survival statistics and p95 with uncleared trials included | Working |
| HTML, JSON and JUnit reports, pass/fail limits for CI | Working |
| Looking inside Postgres and Redis to confirm the layer | Working |
| GitHub Action, one-command demo | Working |
| Published results for LangChain, LlamaIndex, GPTCache and Open WebUI | Planned |

**Known limits:** a server error late in a trial can make the reported time longer than the real leak; the lower bound in the summary shows it. If the search index stays stale for a minute or more, the time for a brand-new question gets coarser, and its range says how coarse. Exact and semantic caches can't be told apart when both leak.

## Read more

- [Design document](docs/DESIGN.md): definitions, timing rules and how the tool is checked
- [How the leak detector decides](learning/08-the-leak-detector.md)
- [How the timing works](learning/09-timing-engine.md)
- [Related projects](learning/07-landscape-and-positioning.md), including Afterimage, zt-ragbench and ForgetCheck. They study leaks in their own test setups; ragtomb is built to measure yours.

Run the tests with `uv run pytest`. To check ragtomb against the demo app's own record, use `RAGTOMB_DEMO=1 uv run pytest tests/test_ground_truth.py` (needs Docker, about 80 minutes).

Built by [Aryan Tripathi](https://www.arytripathi.com).
