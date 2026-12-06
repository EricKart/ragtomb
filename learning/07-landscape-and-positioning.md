# 07 · Landscape and positioning (updated 3 Dec 2026)

Who else works on "deleted data keeps leaking from RAG", what they do, and what is still ours alone. Re-check this before launch: about 10 similar repos started in Oct–Nov 2026.

## The three closest projects (READMEs read in full)

| | ragtomb (planned) | Afterimage (Mohit-Talgotra/RAGLeakage) | zt-ragbench (withnaeem) | ForgetCheck (RAG-Deletion-Tester) |
|---|---|---|---|---|
| Tests **your** RAG over HTTP (black-box) | ✅ | ❌ own ChromaDB testbed | ❌ synthetic simulation | ❌ its own full-stack app |
| Time-resolved | ✅ TTC p50/p95, survival curve | ✅ Kaplan–Meier, simulated clock | partial (parameter sweeps) | ❌ fixed sequence of steps |
| Layer attribution | inferred from query types, confirmed white-box | by switching its own fixes off one at a time | by comparing 6 architectures | replay with retrieval switched off |
| Paraphrases in a similarity band | ✅ | ❌ | ❌ | ❌ |
| Delete / revoke / update | all three | revoke | revoke | delete + revoke |
| CLI, CI exit codes, GitHub Action | ✅ | ❌ | ❌ | ❌ |
| Stars | — | 1 | 0 | 0 |

## Other related work

- **Revocation timing**: prgyya/rag-revocation-window, ayush-govindwar/RAGLeakage, seneca-c137/rag-revocation-research, mithil2k2000-tech/rag-access-control-study, Xenox-developer/rag-response-cache-scope.
- **Deletion verification inside the store** (a non-goal for us, like RAGGuard): VectorLedger, Erasure Proof, Lethe, rag-staleness-check, VectorUnforget. GitHub's "right-to-be-forgotten" topic lists about 34 repos.
- **Papers**: "Ghost Echoes" (deleted records can still shift retrieval results), "Ghost Vectors" (soft-deleted HNSW embeddings can be reconstructed).

## What this means

1. **Survival curves alone are not new.** Afterimage has them. Don't pitch "time-resolved" as the headline.
2. **What is still ours alone:**
   - black-box against *anyone's* stack, with only an endpoint and hooks;
   - layer attribution from outside, using probe classes and paraphrase bands;
   - CI-ready (SLO exit codes, GitHub Action);
   - published, reproducible findings on LangChain, LlamaIndex, GPTCache and Open WebUI.
3. **Positioning line:** "Others study leaks in their own testbed. ragtomb measures them in *yours*."
4. **Cite related work** in the README and the launch post. It reads as confident, and reviewers will find these repos anyway.
5. **Priorities:** the unique parts are weeks 3 and 5. If time slips, cut the GitHub Action first (as planned), never P2 attribution or the findings.

## Check yourself

1. In one sentence, how is ragtomb different from Afterimage?
2. Why is "deletion verification inside the vector store" a non-goal, and who covers it?
3. If an interviewer says "this already exists", what do you answer?
