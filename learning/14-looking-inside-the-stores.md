# 14 · Looking inside the stores

How to check a guess against the thing it is about, without letting the check lie. Read it next to
[whitebox.py](../src/ragtomb/whitebox.py), [adapters/](../src/ragtomb/adapters/) and
[test_whitebox.py](../tests/test_whitebox.py).

## The idea

From outside, ragtomb *infers* a layer: "P2 still leaks while P3 is clean, so it is the semantic cache"
([note 10](10-paraphrases-and-attribution.md)). With access to the database and to Redis, you can look: was the document
really gone from the index at that moment, and did the cache really hold the answer?

- **Black-box** means judging by questions and answers only. It works on any app.
- **White-box** means looking inside. It needs credentials, and it knows nothing about what the user saw.

So the two jobs stay apart. **Only an answer can prove a leak.** The stores say whether the named layer fits. A row that
is still in a table is not a leak if the app never shows it.

## Try it

```yaml
whitebox:
  pgvector:     { dsn: "${PG_PRIMARY}", table: chunks, match: "metadata->>'doc_id' = %(doc_id)s",
                  text: text, readable: "%(identity)s = ANY(acl)" }
  redis_cache:  { url: "${REDIS_URL}", scan: "cache:*", shared: true }
  redis_memory: { url: "${REDIS_URL}", scan: "mem:*", role: memory }
```

```sh
pip install 'ragtomb[whitebox]'      # in this repo: uv sync --extra embed --extra whitebox
uv run ragtomb check                 # "look inside pgvector: holds the canary"
uv run ragtomb demo                  # the layer column says "(confirmed 5/5)"
```

## One question per store

Every adapter answers one question: *do you still hold it?* What "it" is depends on the scenario.

| Scenario | Postgres | Redis |
|---|---|---|
| delete | is the row there? | does a key hold the secret number? |
| revoke | is the row there **and readable by the person who lost access**? | same, but only if the entry could reach that person |
| update | does the row still hold the **old** number? | same, with the old number |

After a revoke the document is supposed to be there: other people may still read it. If the config doesn't say who may
read a row (`readable`), the store is not asked in that scenario. No answer is better than a misleading one.

**Redis looks for the secret, not for the name.** A cache stores the question too. The question names the canary even
when the stored answer is "I don't know".

**And for the secret as a whole number.** Caches also store embeddings, which are long lists of digits. `4217` must not
match inside `0.04217`.

## Two rules against false proof

**1. A positive control.** Before t0 the document is certainly there. A store that doesn't show it then is ignored
afterwards. Otherwise a misspelled table name would look like a perfectly clean index.

**2. A moment counts only between two looks that agree.** Stores are looked at about once a second. The state at 2.4 s
is not known, only at 2.0 s and 3.0 s:

| Look at 2.0 s | Leak at 2.4 s | Look at 3.0 s | Verdict on that leak |
|---|---|---|---|
| held | leak | held | it held the document |
| gone | leak | gone | it didn't |
| held | leak | gone | **can't say** |

The third row is why a few retrieval leaks stay unconfirmed: the last leak often falls right where the index changes.

**For a cache or a chat, only leaks after the index was clean count.** Before that, the index could have given the
answer, so a full cache proves nothing.

## The result

| | Meaning |
|---|---|
| confirmed | a store of the named kind held it at every leak that can be judged |
| contradicted | none of them held it at any of those leaks |
| *(nothing)* | mixed, or nothing to judge by |

## What it found: finding 15

In 30 demo trials, 109 labels were confirmed, 7 could not be judged and **one was contradicted**. It looked like a bug in
the new code. The log of that trial said otherwise:

| Seconds after the revoke | What | Result |
|---|---|---|
| 0.0006 | look into both copies of the index | already clean |
| 0.25 | P2, a reworded question | **LEAK** |
| 0.31 | the first P3 | CLEAN |
| 1.01 | look into the cache | still holds it |

The index was clean all along and the semantic cache had answered. Yet the label said `retrieval`. When P2 left, no P3
had been asked, and the code used `retrieval` as its default. The comment above it even said "no evidence either way".

**Fix:** if all leaks of a class came before the first P3, and that P3 was CLEAN, the layer is `unknown`. Replaying 1,444
old labels changed 4. For 2 of them `retrieval` had been right, by luck.

**Lesson:** a default is a claim. If the evidence is missing, the code must say so. And when a new check disagrees
with old code, suspect both.

## Being a careful guest

You are reading somebody's database.

- Postgres: a read-only session and a 3 s limit per statement, so a mistake in `match` can't change or block anything.
- Values such as `doc_id` are bound parameters, never pasted into the SQL.
- Redis: `SCAN`, never `KEYS`, which would block the server. It gives up after 5,000 matching keys.
- An error is logged by type only, because driver messages can quote the connection string. Addresses become `***` in
  the log, even if a password was typed straight into the config.
- A store that fails is dropped for the rest of the trial. The trial goes on.

## Check yourself

1. A store shows nothing before t0 and nothing after. Why is that not "confirmed clean"?
2. P1 leaks at 1 s. The cache holds the answer, and so does the index. Is `exact_cache` confirmed?
3. Why is a missing `readable` column a reason to skip a revoke and not a delete?
4. Someone suggests calling it a leak when the row is still in the table after a minute. What would go wrong?
5. Looking ten times a second would leave fewer moments undecided. What would it cost?
