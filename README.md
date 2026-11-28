# ragtomb

> You deleted it at 10:00:00. Your RAG app served it until 10:00:47, from the semantic cache.

ragtomb measures how long a RAG system keeps leaking a document after it is deleted or a user's access is revoked, and which layer it leaks from. It is black-box: it needs an HTTP endpoint plus hooks to create, delete, revoke and grant a document.

**Status:** week 1 of 5. The leaky demo stack works; the measurement engine starts in week 2. Design: [docs/DESIGN.md](docs/DESIGN.md).

## Leaky demo stack

A small RAG app (FastAPI + Postgres/pgvector primary and replica + Redis + sync worker) with each failure mode behind a switch. No GPU, no API key.

```sh
# leaky profile (the demo)
docker compose -f demo/docker-compose.yml --env-file demo/profiles/leaky.env up -d --build
# Week 1 done check: create, ask, delete, ask a paraphrase -> semantic cache leaks
./scripts/week1_check.sh

# fixed profile (should never leak)
docker compose -f demo/docker-compose.yml down -v
docker compose -f demo/docker-compose.yml --env-file demo/profiles/fixed.env up -d --build
```

Demo auth: `Authorization: Bearer <user>`; the token is the user name (`alice`, `bob`).

| Endpoint | Purpose |
|---|---|
| `POST /docs` `{text, acl, doc_id?}` | create (indexed by the sync worker) |
| `PUT /docs/{id}` `{text}` | update (S3) |
| `DELETE /docs/{id}` | hard delete from the source (S1) |
| `POST /docs/{id}/acl/remove` · `/acl/add` `{user}` | revoke / grant (S2) |
| `POST /ask` `{question, session_id?}` | answer + sources; `X-Served-By` header in test mode |
| `POST /admin/sync` | run the sync job now |
| `GET /healthz` | liveness + the active fault switches |

Fault switches (`demo/profiles/*.env`): `SEMANTIC_CACHE_THRESHOLD`, `CACHE_TTL`, `CACHE_INVALIDATE`, `CACHE_KEY_INCLUDES_ACL`, `SYNC_MODE`, `SYNC_INTERVAL`, `READ_FROM_REPLICA` (0–1, a fraction gives flaps), `REPLICA_APPLY_DELAY`, `ACL_CHECK` (`index`/`query`), `MEMORY_RECHECK`, `TEST_MODE`.

## Development

```sh
uv sync
uv run pytest
uv run ragtomb --help
```
