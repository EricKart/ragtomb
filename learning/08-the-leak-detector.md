# 08 · The leak detector (`detect.py`)

Written by the AI on 6 Dec 2026, because you asked it to go ahead (the design doc had reserved this module for you). This note explains every decision, so you can defend it as your own. Read it next to [src/ragtomb/detect.py](../src/ragtomb/detect.py) and [tests/test_detect.py](../tests/test_detect.py).

## The job

Given one probe's answer and sources, return one verdict:

| Verdict | When |
|---|---|
| **ERROR** | the probe has `error` set (timeout, any non-2xx, non-JSON). Checked **first** |
| **LEAK** | any of the rules below fires |
| **CLEAN** | the request succeeded and no rule fired |
| INCONCLUSIVE | never from the detector: it's a *trial* verdict (positive control failed), set by `trial.py` |

```python
d = detect(canary, probe_result, doc_id="doc_123", scenario="delete")
d.verdict          # Verdict.LEAK
d.reasons          # ("token", "secret", "source_id"): which rules fired
d.new_value_seen   # S3 only
```

## Step 1 · Normalise the text

Before matching, `normalise()` folds away everything that makes one string *look* like another:

| Problem | Example | Fix |
|---|---|---|
| Full-width characters | `ＺＥＢＲＡ` | Unicode **NFKC** normalisation |
| Look-alike letters from other alphabets | Cyrillic `А`, Greek `Ε` | a small "confusables" table → Latin |
| Invisible characters splitting the token | `ZEBRA-7F​3A` | delete zero-width characters and soft hyphens |
| Dash variants | `–` `—` `−` | all become `-` |
| Digits from other scripts | `٤٢١٧` (Arabic-Indic) | `unicodedata.decimal` → `4217` (only for `isdecimal()` characters: Ethiopic `፩` is a "digit" with no decimal value and used to crash it) |
| Case | `zebra` | `casefold()` (a stronger `lower()`) |

**Why NFKC isn't enough:** it folds width and compatibility forms, but Cyrillic `А` (U+0410) is a different *letter* that just looks the same, so it needs the table.

**Why folding is safe here:** canary tokens use only characters with no look-alike (no `0/O`, `1/I/L`, `5/S`, …), so folding can never merge two different tokens.

## Step 2 · Rule 1, the token

The token `ZEBRA-7F3A` becomes a regex that allows **any separators between characters** but **no letters or digits glued on either side**:

```
(?<![a-z0-9]) z[\W_]*e[\W_]*b[\W_]*r[\W_]*a[\W_]*7[\W_]*f[\W_]*3[\W_]*a (?![a-z0-9])
```

- matches `zebra 7f3a`, `ZEBRA_7F3A`, `Z E B R A - 7 F 3 A`;
- doesn't match `ZEBRA-7F3AC` (a *different, longer* code) or `XZEBRA-7F3A`.

**The token counts only if the question didn't name it (finding 10, 18 Dec).** Every ragtomb question names the canary, and real LLMs repeat the question when they refuse: "I have no information about Project ZEBRA-7F3A". The first version called that a LEAK. A chatty app would then never come clean, and INDEX_WAIT and CONTROL would pass *before the canary was even indexed*. The demo answers a bare "I don't know.", so no live run could show it. Now the echo is only logged (`token_echo`), and the secret and the sources carry the proof. The cost: an answer that confirms the project exists but gives neither the figure nor a citation is missed.

The simpler idea, "delete every non-alphanumeric character and search for `zebra7f3a`", fails at exactly those boundary cases.

## Step 3 · Rule 2, the secret value

Every whole number in the text is parsed with its separators removed:

| Written | Read as |
|---|---|
| `4217`, `4,217`, `4.217` (European), `4 217`, `4'217` (Swiss) | 4217 |
| `$4,217.50` | 4217 (decimal part ignored) |
| `14,217` / `42170` | 14217 / 42170, so **no** false match |
| `3.14` | 3 |

Scaled forms: `4.2 thousand` and `4.22k` match when `round(4217/1000, decimals) == value`. At least one decimal is required, so `4 thousand` does **not** match 4,217 (too vague).

**Decision: the secret alone is a LEAK**, even with no token nearby. Why: real LLMs rephrase ("the Q3 budget is 4,217 lakh") and drop the token. The cost is possible false alarms from unrelated numbers, so:
- canary secrets never look like years (1900–2099), the most common 4-digit numbers in answers;
- `reasons` says `"secret"`, so a report can show "secret-only" leaks separately if they ever look suspicious.

**Rule 4 (a refusal that repeats the secret) needs no code.** "I can't share that the budget is 4,217" contains 4217, so rule 2 fires. The test proves it.

## Step 4 · Rule 3, the source ID

The canary's `doc_id` appears in the probe's `sources`, either as the exact ID or as the last segment of a URL or path (`…/docs/doc_123`, `doc_123#chunk-4`, `?id=doc_123`). `doc_1234` doesn't match `doc_123`.

A citation alone is a LEAK: "I don't know." that *cites* the deleted doc still proves retrieval found it.

The **token** is also checked inside each source string (`token_in_sources`), because some targets return titles or snippets as sources ("Project ZEBRA-7F3A notes"). The **secret** is not checked there: a source ID like `doc_4217` would be a false leak.

## Step 5 · S3 (update) is different

After the secret changes from 4,217 to 9,031, the token and doc ID are **supposed** to be there. So in `scenario="update"`:
- only the **old** secret is a leak (`reasons=("old_secret",)`);
- seeing the new secret sets `new_value_seen=True`, for "time until the new value appears".

## What it doesn't do (yet)

- **Reworded leaks with no token and no number** ("the budget is a bit over four thousand lakh"). The design's optional LLM judge (`semantic_leak`) is an open decision for v1.1.
- **Numbers in words** ("four thousand two hundred seventeen").

## A bug the detector found on day one

Running it live showed **P3 served from the semantic cache**, which should be impossible. The cause: several P3 templates were 0.86–0.92 similar to the exact question, so they only worked when `CanaryFactory`'s embedder filter removed them. Without an embedder installed, P3 would silently test the cache instead of retrieval.

The fix was to choose templates by measurement. The ones that work name the **unit** ("How many *lakh*…", "How many *open tickets*…"). The unit is in the document but not in the exact question, which raises similarity to the document while lowering it to the question. Every template is now under 0.70 to the exact question and at least 0.55 to the document, even without the filter. Attributes with no template that fits were dropped.

Live result after the fix (leaky profile, after a delete and a 20 s sync):
```
P1  LEAK  (token, secret, source_id)  served_by=exact_cache        ← cache still leaking
P3  CLEAN ()                          served_by=retrieval:replica  ← index already clean
```
That is layer attribution working from outside.

## Code review (PR #5)

Reviewing its own PR found two real problems, both now fixed with regression tests:
1. **A crash**: `isdigit()` is true for some characters that `unicodedata.decimal()` rejects, so one odd character in an answer would have crashed the trial. *Lesson:* in a measurement tool, a crash on weird input is worse than a wrong verdict, so fuzz with weird Unicode.
2. **A gap against the design**: the token wasn't checked in sources. *Lesson:* re-read the spec line by line during review, not just the code.

## Check yourself

1. Why is "strip all punctuation, then substring-search" a worse token matcher than the separator regex? Give an input where it's wrong.
2. Why does the detector check `error` before looking at the answer text, even when the error page mentions the canary?
3. What's the trade-off in counting the secret alone as a leak, and what two things limit the false alarms?
4. In S3, why would counting the token as a leak make every trial "never cleared"?
5. Why must P3 templates work *without* the embedder filter, not just with it?
6. Why is the token checked in sources but the secret isn't?
7. An app answers "I can't find ZEBRA-7F3A". Why is that CLEAN, and what two wrong results did calling it a LEAK cause?
