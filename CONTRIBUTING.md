# Contributing

1. Run `uv sync --locked --extra server`.
2. Add a targeted fixture or characterization case with an independent expected upstream wire contract.
3. Exercise direct fixtures and the pinned gateway when the change touches an adapter or gateway route.
4. Run Ruff, strict mypy, and pytest. Use `uv lock` when changing pinned dependencies.

```sh
uv run --locked --extra server ruff check src tests migrations examples upstream
uv run --locked --extra server ruff format --check src tests migrations examples upstream
uv run --locked --extra server mypy src tests migrations examples
uv run --locked --extra server pytest -m 'not gateway and not storage and not live'
```

Use a disposable database for integration tests. The storage tests write data and the API applies Alembic migrations before startup in Compose.

```sh
cp .env.example .env
docker compose up --build --wait lab
set -a
. ./.env
set +a
export LAB_TEST_GATEWAY=http://localhost:4000
export LAB_TEST_DATABASE_URL="postgresql+asyncpg://lab:$POSTGRES_PASSWORD@localhost:5432/lab"
export LAB_TEST_REDIS_URL=redis://localhost:6379/0
uv run --locked --extra server pytest -m 'not live'
```

The live marker requires `LAB_TEST_LIVE=1` and at least one explicitly selected alias in `LAB_TEST_LIVE_OPENAI`, `LAB_TEST_LIVE_ANTHROPIC`, or `LAB_TEST_LIVE_OLLAMA`. Changes to LiteLLM itself belong in an upstream checkout. The upstream repro and local proposal live under [upstream](upstream/README.md).
