# Benchmarks

Measured on December 16, 2026 with Python 3.11.18 under WSL2 on an Intel Core i5-9300H. LiteLLM 1.113.5 and the deterministic HTTP fixture ran as separate processes on loopback. The run alternated which path was measured first for each pair. Each path used 20 warmups and 200 measured requests at concurrency one, using reused HTTP connections and the same short prompt and token cap.

| Scope | p50 ms | p95 ms | p99 ms |
| --- | ---: | ---: | ---: |
| Client → LiteLLM → fixture | 19.411 | 20.401 | 21.123 |
| Client → fixture | 2.023 | 2.418 | 2.577 |
| Paired gateway-path delta | 17.356 | 18.495 | 19.286 |

The last row takes the quantiles of per-pair differences. It includes proxy processing and the extra local HTTP transport hop. The fixture performs zero model inference. These numbers apply to this local setup and workload.
The recorded output is in [benchmarks/local-wsl2.json](benchmarks/local-wsl2.json).

```sh
docker compose up --build --wait gateway
export LITELLM_MASTER_KEY=YOUR_LOCAL_GATEWAY_KEY
uv run --locked --extra server llm-lab benchmark --samples 200 --warmups 20
```

Use the command's JSON output alongside the exact gateway version and environment when comparing changes. A container run can differ from the separate-process run above.
