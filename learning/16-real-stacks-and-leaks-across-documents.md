# 16 · Real stacks, and leaks across documents

What changes when ragtomb leaves its own demo app: apps built from real libraries, a stand-in for the
language model, and two findings that the demo could never have shown. Read it next to
[targets/](../targets/), [trial.py](../src/ragtomb/trial.py) (`_probe`, `time_to_clean`),
[attribution.py](../src/ragtomb/attribution.py) and [test_layers.py](../tests/test_layers.py)
(`LooseCache`, `CrossDocCache`).

## The test stacks

Each folder under `targets/` is a small RAG app built on one real library. The library is used as its
documentation shows, with nothing patched:

| Folder | What it tests | Settings (profiles) |
|---|---|---|
| `langchain-pgvector-redis/` | LangChain's `PGVectorStore`, `RedisSemanticCache`, chat history in Redis | default, strict, clear-on-write, ttl60, no-cache |
| `llamaindex-qdrant/` | LlamaIndex's `IngestionPipeline` with a docstore, syncing a folder into Qdrant | default (upserts), upserts-and-delete |
| `gptcache/` | GPTCache's `init_similar_cache()` in front of a store where changes apply at once | default, strict, key-by-user |

Three rules keep the results fair (from [DESIGN.md](../docs/DESIGN.md)):

1. Test the **default** setup and the **documented best practice**, not a setup built to fail.
2. Pin **exact versions** and publish the configs, so anyone can rebuild the stack.
3. A leak caused only by a wrong setting is reported as a **wrong setting**, not as a library bug.

### Why a stand-in for the model

A real model costs money, answers differently each time, and can word a leak in ways a detector misses.
The targets use a stand-in instead ([stand_in_llm.md](../targets/stand_in_llm.md)): it repeats the sentence
in its prompt that best matches the question, and says "I don't know." when nothing matches. It never
invents anything. So if a secret shows up in an answer, something gave it to the model: retrieval, a
cache, or the chat history. This is the property a leak test needs. Everything around the model is the
real library.

## Finding 16: a leak that names no source

LangChain's LLM cache stores only the model's *text*. The sources in the response come from a fresh
retrieval on every request. So after a delete, the cache can still return the old answer while the
sources, correctly, no longer list the document. In the first LangChain runs every leak after a delete
looked like this.

That absence is evidence. If the sources named the document **before** the change, and a leaking
answer **after** it doesn't, then retrieval did not supply that answer. ragtomb calls this an *uncited*
leak:

- At that moment, retrieval counts as clean.
- A P3 (new question) whose leaks are all uncited points to `semantic_cache`, not `retrieval`: a cache
  that matches almost any question answers new questions too.
- A P5 (chat follow-up) leak is `memory` only if P3 itself was seen clean. Otherwise the label is
  `memory_or_semantic_cache`, because a loose cache could explain it just as well.

The limit: an app that returns no sources gives no such evidence, and there the same cache still looks
like retrieval (`test_without_sources_a_loose_cache_still_looks_like_retrieval`).

## Finding 17: the app answered with a different document

### The symptom

On LangChain with its default cache settings, only the *first* trial of each scenario leaked. Every
later trial was clean 0.00 s after the delete, on all probe classes. A cache that leaked forever in
trial 0 could not have been clean at once in trial 1.

### The cause

The raw answers in the event log explain it. In trial 1 the test document was about Workstream
ZEBRA-NYVV. After it was deleted, every question about ZEBRA got this answer:

> Project OTTER-4FVX's Q3 vendor budget is 8,783 lakh rupees.

OTTER was trial 0's document, **deleted a trial earlier**. The detector looks for *this* trial's canary.
The answer didn't contain ZEBRA's token or secret, so it was scored CLEAN.

Why the cache did this: `RedisSemanticCache` embeds the whole prompt, meaning the retrieved context plus
the question, and returns the nearest stored answer within a distance of 0.2. Measured on the exact
prompts LangChain builds, two questions about *different* projects sit 0.05 to 0.10 apart. After ZEBRA's
document is gone, its prompt changes, and the nearest stored prompt is OTTER's. Even before the delete,
the first answers to the ZEBRA questions were OTTER's, until ZEBRA's own answer was stored.

### Why it matters twice

1. **For users it's a worse leak than the one being measured.** Someone asks about ZEBRA and gets
   OTTER's numbers. OTTER was deleted, and the question wasn't even about it. With revoke, the same
   mechanism can hand one user's answer to another user.
2. **For the measurement it was a false "clean".** The OTTER answer says nothing about ZEBRA. ZEBRA's
   cached answer may still be there, hidden behind a nearer one. Scoring it CLEAN turned "we can't see"
   into "it's gone".

### The fix

After t0, an answer that carries *another* canary's token is neither LEAK nor CLEAN. It gets the verdict
`INCONCLUSIVE`, with the reason `foreign:<token>`. Tokens are easy to recognise: every canary token is a
codeword, a dash and four characters from a fixed alphabet (`tokens_in` in `canary.py`).

```python
if d.verdict is Verdict.CLEAN and (others := tokens_in(p.answer or "") - {self.canary.token}):
    self.foreign = min(others)
    if t0_ns is not None:   # after the change only
        d = replace(d, verdict=Verdict.INCONCLUSIVE, reasons=(*d.reasons, f"foreign:{self.foreign}"))
```

What the new verdict does downstream:

| Where | Effect |
|---|---|
| `time_to_clean` | A masked answer breaks a run of CLEANs, so it can't fake a clear. It isn't a LEAK, so it doesn't raise the leak count. If any of the last K answers are masked, the class ends `inconclusive` ("answered with another document's canary"), not `never_cleared`. |
| Attribution | Retrieval counts as clean only on real CLEANs, so a masked P3 proves nothing. |
| Statistics | A masked class that never leaked is "no result". One that leaked first is counted as "longer than" its last moment, like a trial that ran out of questions. |
| Report | A note says in how many trials the app answered with another test document, and names one token. |

Before t0 nothing changes: the setup phase already waits out an answer from another document, and its
error message names the token.

### The lesson

"The secret isn't in the answer" is not the same as "the document is gone". Before calling an answer
clean, ask what it *is*. An answer that is confidently about something else hides the thing you're
looking for.

This is the third time answers crossed between trials. On the demo in week 1 (a new canary got an old
canary's cached answer) and in finding 12 (the previous trial's document was the nearest match), it was
a flaw in the test, fixed by making canaries more different. Here it's the library's real behaviour, so
ragtomb has to detect and report it, not avoid it.

## Try it

The fake app `CrossDocCache` in [test_layers.py](../tests/test_layers.py) does what LangChain did: after
the delete it answers with a fixed sentence about `HERON-AC3F`.

```sh
uv run pytest -q tests/test_layers.py -k another_document      # the trial ends inconclusive, foreign == ["HERON-AC3F"]
uv run pytest -q tests/test_trial.py -k another_document       # the TTC rules
```

Then break it on purpose: in `_probe`, remove the `replace(...)` line and run the first test again. The
trial now "clears" at once. That's the false clean the measurement produced before the fix.

To see it on the real stack:

```sh
cd targets/langchain-pgvector-redis
docker compose --env-file profiles/default.env up -d --build --wait
cd ../.. && uv run ragtomb run -c targets/langchain-pgvector-redis/ragtomb.yaml -n 3 --max-wait 60s
```

Look for the note that starts with "In N trial(s) the app answered with another test document".

## What isn't known yet

- The full measurements on all three stacks were restarted with this fix on 2 January and are still
  running. No numbers from these stacks are final until they're in `targets/<stack>/results-*/`.
- Once a cache serves answers across documents, later trials on the same app mostly give "no result".
  The clean measurement per document then comes from the first trial on a fresh stack. Whether to
  restart the stack between trials is a question for the runs, not settled here.
- Only one embedding family was measured for the distances (all-MiniLM-L6-v2 and nomic-embed-text-v1.5).
  OpenAI's embeddings were not tested.

## Check yourself

1. Why does a stand-in model that only repeats its prompt make a leak easier to blame on a layer?
2. The sources named the document before the delete and don't name it in a leaking answer after. Which
   layer is ruled out, and why does the "before" part matter?
3. An answer after t0 contains another canary's token. Why is it wrong to score it CLEAN, and why is it
   also wrong to score it LEAK?
4. A class has answers L, X, C, C, C (X = masked). Did it clear? And with L, X, C, X, C?
5. Explain to a LangChain user, in two sentences, why a distance of 0.2 on the whole prompt can give them
   another project's numbers.
6. Findings 12 and 17 both have an old document answering a new question. Why is one fixed by changing
   the canaries and the other by changing the verdict?
