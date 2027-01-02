# Real stacks to test

Each folder is a small RAG app built on one real library, with a `docker-compose.yml`, a `ragtomb.yaml` and
`profiles/` for each setting that gets tested. Everything binds to localhost. The versions are pinned in each
`requirements.txt` and compose file, so anyone can rebuild the stack a result came from.

| Folder | Stack | App port | Profiles |
|---|---|---|---|
| `langchain-pgvector-redis/` | LangChain, PGVectorStore, RedisSemanticCache, Redis chat history | 8101 | default, strict, clear-on-write, ttl60, no-cache |
| `llamaindex-qdrant/` | LlamaIndex IngestionPipeline with a docstore, syncing a folder into Qdrant | 8102 | default (upserts), upserts-and-delete |
| `gptcache/` | GPTCache `init_similar_cache()` in front of a store where changes apply at once | 8103 | default, strict, key-by-user |
| `open-webui/` | Open WebUI 0.14.3 as shipped, knowledge bases shared per user, driven through its API by a client that acts like its web page | 8104 | default |

All of them use the same stand-in for the language model: see [stand_in_llm.md](stand_in_llm.md).

Run one setting:

```sh
cd targets/<folder>
docker compose --env-file profiles/<profile>.env up -d --build --wait
cd ../.. && ragtomb run -c targets/<folder>/ragtomb.yaml -n 5 --max-wait 90s
docker compose -f targets/<folder>/docker-compose.yml down -v
```

Each stack uses the library's default setup, plus the setting its documentation recommends where one exists. A
leak that only happens because of a wrong setting is reported as a wrong setting.
