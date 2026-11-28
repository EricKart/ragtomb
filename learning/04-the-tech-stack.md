# 04 · The tech stack

One section per tool: what it is, why we use it, and where it shows up in this repo.

## Docker and Docker Compose
**What:** Docker runs a program in a container, an isolated box with its own filesystem and dependencies. Compose starts several containers together from one YAML file and puts them on a private network where they reach each other by service name (`pg-primary`, `redis`).
**Here:** [demo/docker-compose.yml](../demo/docker-compose.yml).
**Worth knowing:**
- `depends_on: {condition: service_healthy}` waits for a **healthcheck** to pass, not just for the container to start. Postgres takes a few seconds to be ready.
- `--env-file demo/profiles/leaky.env` fills the `${VAR:-default}` placeholders in the YAML, which is how one Compose file serves both profiles.
- Named **volumes** keep database data between restarts. `docker compose down -v` deletes them for a clean slate.
- `x-app-env: &app-env` / `*app-env` is a YAML **anchor/alias**: write the environment once, reuse it in two services.

## PostgreSQL streaming replication
**What:** the primary writes every change to its WAL (write-ahead log). A replica streams the WAL and replays it, staying a read-only copy a little behind.
**Here:** [00-replication.sh](../demo/postgres/primary/00-replication.sh) (replication user + `pg_hba.conf` rule allowing it), [replica/entrypoint.sh](../demo/postgres/replica/entrypoint.sh) (`pg_basebackup -R` clones the primary and writes the "I'm a standby" settings).
**Learn more:** Postgres docs, "High Availability, Load Balancing, and Replication", sections on streaming replication and `recovery_min_apply_delay`.

## pgvector
**What:** a Postgres extension adding a `vector` column type and distance operators: `<->` (Euclidean), `<=>` (cosine distance), `<#>` (negative inner product).
**Here:** [01-schema.sql](../demo/postgres/primary/01-schema.sql), the search SQL in [store.py](../demo/app/ragdemo/store.py).
**Worth knowing:** without an index pgvector does an exact scan; HNSW/IVFFlat indexes are faster but approximate.

## Redis
**What:** an in-memory key-value store. Keys can expire on their own (`SET key value EX 600`). Also has sets (`SADD`/`SMEMBERS`), lists (`RPUSH`/`BLPOP`) and pipelines (send many commands in one round trip).
**Here:** caches ([cache.py](../demo/app/ragdemo/cache.py)), memory ([memory.py](../demo/app/ragdemo/memory.py)), and the sync queue: the app `RPUSH`es a change, the worker `BLPOP`s (waits until something arrives).
**Try:** `docker compose -f demo/docker-compose.yml exec redis redis-cli --scan --pattern 'cache:*'` while the stack runs.

## FastAPI
**What:** a Python web framework. You declare request bodies as Pydantic models and it validates incoming JSON for you. Plain `def` endpoints run in a thread pool, so blocking database calls are fine.
**Here:** [main.py](../demo/app/ragdemo/main.py). Visit `http://localhost:8000/docs` while it runs for auto-generated interactive API docs.

## Pydantic v2
**What:** define data shapes as classes; Pydantic validates and converts input (e.g. `"10m"` → `600.0` via our `Duration` type).
**Here:** [src/ragtomb/config.py](../src/ragtomb/config.py). `extra="forbid"` turns a typo in `ragtomb.yaml` into an error instead of being silently ignored.

## Typer and Rich
**What:** Typer turns typed Python functions into CLI commands with `--help` for free. Rich prints coloured output and tables.
**Here:** [src/ragtomb/cli.py](../src/ragtomb/cli.py).

## httpx + anyio (from week 2)
**What:** httpx is an HTTP client with an async API; anyio runs many probes concurrently with structured concurrency (task groups, cancellation, limits). You'll use these in the probe scheduler. Read anyio's "Task groups" and "Synchronization primitives / CapacityLimiter" docs before week 2.

## uv
**What:** a fast Python package and project manager: `uv sync` creates `.venv` and installs everything from `pyproject.toml`; `uv run <cmd>` runs inside it. Install: `brew install uv`.

## pytest
**What:** the test runner. Functions named `test_*` in `tests/` are tests; `@pytest.mark.parametrize` runs one test over many inputs; `tmp_path` and `monkeypatch` are built-in fixtures.
**Here:** [tests/test_config.py](../tests/test_config.py). Your leak-detector tests in week 2 will be mostly `parametrize` tables of (answer text, expected verdict).

## Check yourself
1. What's the difference between `depends_on` with and without `condition: service_healthy`?
2. Why does the semantic cache need Redis sets in addition to plain keys?
3. What does `extra="forbid"` protect a ragtomb user from?
