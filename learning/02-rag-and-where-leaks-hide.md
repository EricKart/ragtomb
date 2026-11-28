# 02 · RAG, and where leaks hide

## RAG in one paragraph

**Retrieval-Augmented Generation**: instead of hoping a language model memorised your company's documents, you *search* your documents for the passages most relevant to the question, then hand those passages to the model and ask it to answer from them. Two halves: **retrieval** (find passages) and **generation** (write the answer). Our demo skips real generation (the answer is just the top passage) because we're testing the plumbing.

## Embeddings: turning text into a point in space

An **embedding model** turns a piece of text into a list of numbers (a vector). Ours, `all-MiniLM-L6-v2`, gives 384 numbers per text. Texts with similar meaning land close together:

- "What is ZEBRA's Q3 vendor budget?" and "What's the Q3 vendor budget for ZEBRA?" → very close
- "What is ZEBRA's Q3 vendor budget?" and "When does the office open?" → far apart

**Cosine similarity** measures closeness as the angle between two vectors: 1.0 = same direction, 0 = unrelated. If vectors are normalised to length 1 (we do this), cosine similarity is just the dot product: multiply matching positions and add them up.

pgvector writes **cosine distance** as `a <=> b`, which is `1 − similarity`. That's why the SQL has `1 - (embedding <=> query)` as the score and `ORDER BY embedding <=> query` to get the closest first.

## Chunking

Long documents are split into **chunks** (we use ≤ 800 characters, split on blank lines) and each chunk gets its own embedding. Retrieval returns chunks, not whole documents. Each chunk remembers which `doc_id` it came from, so the answer can cite its **sources**.

## The leak layers, one by one

### 1. Exact answer cache
Store `question text → answer`. Same text again → instant answer, no search.
**Why it leaks:** the cache key is the question, not the document. Deleting a document doesn't tell the cache which answers were built from it, unless you track that (we keep `bydoc:<doc_id>` sets for exactly this, used only when `CACHE_INVALIDATE=1`).
**Probe that catches it:** P1, repeating the exact question.

### 2. Semantic cache
Store `question embedding → answer`. A new question whose embedding is close enough (≥ 0.88) reuses the old answer. Tools like GPTCache and LangChain's Redis semantic cache do this to save LLM costs.
**Why it leaks:** same as above, plus it's fuzzier: questions nobody has asked before still hit.
**Probe that catches it:** P2, paraphrases with similarity 0.85–0.95 to the warm-up question. Close enough to hit the cache, different enough to miss the exact cache.

### 3. Retrieval index (and its sync lag)
The index is a *derived copy* of the source. Something has to copy changes over: a periodic job, or an event per change.
**Why it leaks:** between the delete and the next sync, the index still holds the chunk.
**Probe that catches it:** P3, a never-asked question (similarity < 0.7 to anything cached) that still targets the secret. Only retrieval can answer it. P4 checks the sources list of any answer.

### 4. Read replicas
A replica is a read-only copy of the database kept up to date by streaming the primary's change log (WAL). It's always slightly behind (**replication lag**).
**Why it leaks:** the delete happened on the primary, the read hits the replica, which hasn't applied it yet. If reads go to different copies at random, you see **flapping**: leak, clean, leak, clean.

### 5. Permission (ACL) checks at the wrong time
An **ACL** (access control list) says who may read a document. Two places to check it:
- **Index time:** copy the ACL onto each chunk at sync, filter on that copy. Fast, but stale until the next sync. (leaky)
- **Query time:** join against the live `documents` table inside the search query. Always current. (fixed)

### 6. Conversation memory
Chat apps feed earlier turns back into the next answer. If the earlier turn quoted the secret, a follow-up can repeat it, even though retrieval and caches are clean.
**Probe that catches it:** P5, a follow-up in the same session that discussed the canary before the delete. Compare with the same question in a new session: if only the old session leaks, it's memory.

## Attribution: guessing the layer from outside

ragtomb can't see inside the app. It infers the layer from *which kinds of question still leak*:

| P1 exact | P2 paraphrase | P3 novel | Most likely layer |
|---|---|---|---|
| leak | clean | clean | exact cache |
| leak | leak | clean | semantic cache |
| leak | leak | leak | retrieval (index / replica) |

Like a doctor diagnosing from symptoms: reliable enough to be useful, so it's always labelled "inferred", and checked against the demo app's `X-Served-By` header.

## Check yourself

1. Why is P2's similarity band 0.85–0.95 and not "as similar as possible"?
2. Why must P3 be below 0.7 to *every* warm-up query, not just the exact one?
3. Retrieval reads a replica 50% of the time and the replica lags 3 s. Sketch what ragtomb's probe results look like for the first 5 s after a delete.
4. Which leaks does `CACHE_KEY_INCLUDES_ACL=1` fix by itself, and which does it not?
