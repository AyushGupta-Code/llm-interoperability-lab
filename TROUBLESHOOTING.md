# Troubleshooting

| Symptom | Check |
| --- | --- |
| Compose requires a variable | Copy `.env.example` to `.env` and set the Lab key, gateway key, and URL-safe PostgreSQL password. |
| Lab health returns 503 | Check `docker compose logs migrate postgres redis` and confirm Alembic reached head. |
| Gateway gives 401 | Use `LITELLM_MASTER_KEY` for port 4000 and `LAB_API_KEY` for port 8000. |
| No provider egress observed | Check both fixture URLs from the calling process. Host ports are 8081/8082 and container port is 8080. Confirm the gateway routes point at the corresponding mock services. |
| Session update gets 409 | Read the latest revision. Retrying the original operation requires its original idempotency key and body. |
| Session returns 404 | A session expires at its creation TTL. Confirm the Redis data volume and the original session ID. |
| Batch remains queued or running | Check API logs and PostgreSQL availability. After a crash, a claim is eligible for recovery when its lease expires. |
| Ollama returns connection errors | Confirm the configured URL is reachable from the gateway container and the model was pulled. Consult Ollama's binding configuration when using a host server. |
| Provider rejects compaction | Confirm the selected model supports the operation and the provider key has access. Use portable history trimming when the native feature is unavailable. |
| Installed SDK has no CLI dependencies | Install the project with `[server]` for `llm-lab` commands. |
