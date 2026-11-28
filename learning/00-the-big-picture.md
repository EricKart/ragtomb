# 00 · The big picture

## The problem in one story

A company runs an internal chatbot over its documents (a RAG app). Someone uploads a file by mistake: salaries, or a customer's data. They delete it at 10:00:00. The admin panel says "deleted".

But the chatbot keeps answering questions about it until 10:00:47. Why? Because the document was never in just one place. Copies of it, or of answers built from it, were sitting in:

- an **answer cache** ("we answered this exact question before, reuse the answer");
- a **semantic cache** ("we answered a *similar* question before, reuse that");
- the **vector index** (the search index is rebuilt every 20 seconds, so it hasn't noticed yet);
- a **database replica** (a read-only copy of the database that is a little behind);
- **conversation memory** (the chat remembers what it said five minutes ago).

Deleting the source file doesn't clean any of those immediately. The same happens when a user's access is **revoked**: the chatbot can keep showing them a document they're no longer allowed to see.

Nobody measures this today. Teams assume "delete" means gone.

## What ragtomb does

ragtomb is a command-line tool that answers two questions about any RAG app:

1. **How long** does the app keep leaking a document after it is deleted or access is revoked? (Reported as *time-to-clean*, TTC: median and 95th percentile over many trials.)
2. **Which layer** is it leaking from? (Exact cache, semantic cache, retrieval, or memory.)

It works **black-box**: it only talks to the app over HTTP, like a user would. You give it:

- the URL of the app's question endpoint (`/ask`);
- "hooks": how to create, delete, revoke and grant a document in that app.

Then ragtomb plants a fake document (a **canary**), deletes it, and keeps asking questions very fast to see when the canary stops appearing in answers.

## Why it's worth building

- The design doc's landscape review found no existing tool that measures this over time, per layer, against any stack.
- It's a measurement tool, so it has to be *correct*. Proving it's correct (testing it against a system where you already know the right answer) is strong engineering and strong interview material.
- It launches with real findings ("here's how long LangChain / LlamaIndex / GPTCache / Open WebUI keep serving deleted content"), which is what gets attention.

## The two halves of the repo

```
ragtomb/
├── src/ragtomb/      ← the TOOL (what we ship on PyPI)
├── demo/             ← a deliberately LEAKY RAG app (the thing we test the tool against)
├── docs/DESIGN.md    ← the design doc
├── examples/         ← ragtomb config for the demo app
├── scripts/          ← manual checks
├── tests/            ← pytest tests for the tool
└── learning/         ← these notes
```

Why build a leaky app ourselves? Because to trust a thermometer, you first test it in water whose temperature you already know. The demo app has a switch for every kind of leak, so we know the correct answer before ragtomb measures it. It also has a `fixed` mode that should never leak, to check ragtomb doesn't raise false alarms.

## The 5-week roadmap

| Week | Dates | What gets built | How we know it's done |
|---|---|---|---|
| 1 | 29 Nov – 5 Dec | Design doc, repo skeleton, the leaky demo app | By hand with curl: delete a doc, ask a reworded question, the semantic cache still answers with it |
| 2 | 6 – 12 Dec | Canary generator, **leak detector**, **trial state machine**, **timing engine**, event log | `ragtomb run` gives a TTC per trial; with a 20 s sync interval, p95 TTC < 21 s |
| 3 | 13 – 19 Dec | Paraphrase probes, sources/memory probes, layer attribution, **statistics**, revoke and update scenarios | Attribution matches the app's hidden ground truth ≥ 95% of the time; `fixed` profile shows zero leaks |
| 4 | 20 – 26 Dec | White-box adapters, HTML/JUnit reports, SLO exit codes, GitHub Action, `ragtomb demo` | `ragtomb demo` runs in < 60 s; CI fails on `leaky`, passes on `fixed` |
| 5 | 27 Dec – 2 Jan | Run against 4 real stacks, write the findings post, publish | Results reproduced twice; `pipx install ragtomb` works; post is live |

**Bold** items are the ones you write yourself (the design doc says so on purpose: they decide whether every number is right, and they're what you'll explain in interviews). I write the plumbing around them and review your code.

## Check yourself

1. Name the five places a deleted document can still be served from, and say in one sentence why each one lags.
2. Why does ragtomb need the delete *hook* instead of just being told "I deleted it"?
3. Why build a leaky demo app instead of testing ragtomb straight on LangChain?
