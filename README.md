# LLM Interoperability Lab

Test what LiteLLM forwards to an upstream provider and what it returns to the caller. The lab sends controlled requests through the pinned gateway, records provider-facing requests in deterministic HTTP fixtures, and checks the endpoint, field mappings, stream lifecycle, error envelope, and normalized output. A response can be valid JSON while its gateway silently drops a system instruction, changes a tool-call relationship, or omits a schema. Each check records the expectation and observation.

## Quick start

Requires Python 3.11+, uv, and Docker Compose v2 for the service stack. The default configuration uses deterministic providers and requires zero paid API credentials.

```sh
cp .env.example .env
docker compose up --build --wait lab
uv sync --locked --extra server
set -a
. ./.env
set +a
uv run --locked --extra server llm-lab run
```

The CLI writes JSON and Markdown to `reports/`. Use `llm-lab cases` to list case IDs and repeat `--case` to select individual cases. Persist a run through the API or SDK. The CLI also runs directly against a candidate LiteLLM instance with `LAB_GATEWAY_URL`, `LAB_OPENAI_FIXTURE` and `LAB_ANTHROPIC_FIXTURE`. Copy the model aliases from [config/litellm.yaml](config/litellm.yaml) into that instance's config.

```sh
curl -sS http://localhost:8000/runs \
  -H "Authorization: Bearer $LAB_API_KEY" \
  -H 'Content-Type: application/json' \
  -d '{"cases":["responses-openai.tool_stream","chat-anthropic.tool_result"]}'
```

## Compatibility matrix

The default feature cases cover text, leading system instructions, multi-turn history, tool calls and results, JSON Schema, text and tool streaming, usage, and length termination. Results are specific to the aliases, fixture contracts, and gateway version used.

| Caller API | Provider fixture | Provider egress | Verified route |
| --- | --- | --- | --- |
| OpenAI Chat Completions | OpenAI | Chat Completions | Native |
| OpenAI Responses | OpenAI | Responses | Native |
| Anthropic Messages | Anthropic | Messages | Native |
| OpenAI Chat Completions | Anthropic | Messages | Translated. Structured output uses a forced tool on this model. |
| OpenAI Responses | OpenAI | Chat Completions | Translated via explicit bridge opt-in |

The local compatibility run produced 69 passes and one explicitly unsupported case across 70 probes. The suite also includes provider failures and configured fallback. [Compatibility details](COMPATIBILITY.md)

## Architecture

```mermaid
flowchart LR
    SDK[Python SDK] --> API[Lab API]
    API --> Runner[Compatibility runner]
    CLI[CLI] --> Runner
    Runner --> G[LiteLLM]
    G --> O[OpenAI fixture]
    G --> A[Anthropic fixture]
    O -->|captured egress| Runner
    A -->|captured egress| Runner
    API --> R[(Redis sessions and wakeups)]
    API --> P[(PostgreSQL runs and batches)]
    Worker[Batch worker] --> R
    Worker --> P
    Worker --> Runner
```

## Python SDK

```sh
uv build
python -m pip install dist/llm_interoperability_lab-0.1.0-py3-none-any.whl
```

```python
import os

from llm_lab.models import RunRequest
from llm_lab.sdk import Client

with Client("http://localhost:8000", token=os.environ["LAB_API_KEY"]) as client:
    report = client.run(RunRequest(cases=["chat-openai.text"]))
    print(client.report_markdown(report.id))
```

See the [synchronous example](examples/sync_client.py), [asynchronous batch example](examples/async_batch.py), and [curl commands](examples/curl.md). Install the `server` extra for the CLI, API, and worker. The basic SDK needs only HTTPX and Pydantic.

## Live providers

Supply the desired provider credential and model in `.env`. Ollama uses the configured URL and a model already pulled into the Ollama instance. Restart the gateway with the live override.

```sh
docker compose -f compose.yaml -f compose.live.yaml up --wait gateway
uv run --locked --extra server llm-lab live live-openai openai responses --execute
uv run --locked --extra server llm-lab live live-anthropic anthropic messages --execute
uv run --locked --extra server llm-lab live live-ollama ollama chat --execute
```

Live runs operate on the selected deployment and can incur charges. Supply both `--input-rate` and `--output-rate` in USD per million tokens for an uncached cost estimate. The deterministic matrix has fixture evidence. Live coverage, model capabilities, and provider-native batch support vary by deployment. [Compatibility details](COMPATIBILITY.md)

## Benchmarks and development

A local loopback benchmark on the pinned gateway used 200 measured requests per path after 20 warmups. Gateway p50 was **19.411 ms** and direct fixture p50 was **2.023 ms**. The paired gateway-path delta was **17.356 ms** at p50. [Methodology and p95/p99](BENCHMARKS.md)

```sh
uv run --locked --extra server pytest -m 'not gateway and not storage and not live'
uv run --locked --extra server ruff check src tests migrations upstream
uv run --locked --extra server mypy src tests migrations examples
```

[Architecture](ARCHITECTURE.md) · [Research](RESEARCH.md) · [Contributing](CONTRIBUTING.md) · [Troubleshooting](TROUBLESHOOTING.md) · [Changelog](CHANGELOG.md)
