# Compatibility scope

- **Chat Completions.** Text messages, function tools, tool results, structured schemas, sampled temperature, token cap, text and tool deltas, usage, and finish reason.
- **Responses.** Text messages, function call and output items, opaque previous response IDs on the original deployment, structured schemas, typed terminal responses and deltas, and standalone OpenAI compaction.
- **Anthropic Messages.** Leading system blocks, text and standard tool blocks, tool-result error flags, a required output cap, and output schemas for compatible models. Role and ordering restrictions raise explicit errors.
- **Ollama.** Opt-in text inference through a configured LiteLLM Chat deployment. Model and version determine support for tools and structured outputs. Check a specific alias rather than applying the OpenAI fixture results to it.
- **Native batches.** OpenAI Files and Batches and Anthropic Message Batches use separate provider contracts. Tests exercise those contracts with HTTP fixtures. The optional native CLI exposes submission, status, cancellation, and result retrieval. The application batch implementation is independently tested with PostgreSQL.
- **Native compaction.** OpenAI standalone native-shaped compaction is exercised against a fixture through LiteLLM. Anthropic on-demand signed block replay is exercised using a mocked HTTP transport. Actual provider compaction and billing require a separate opt-in run.
- **Unsupported canonical content.** Multimodal blocks, hosted/remote tools, reasoning and signature items, annotations, citations, refusals, and arbitrary vendor options are outside the canonical subset. The native compaction workflow preserves opaque or signed provider data through its dedicated wire path. Unsupported request mappings fail before transport. Unexpected provider payloads retain their reason in the compatibility report.

A report row identifies provider, model alias, caller API, endpoint, fixture-only upstream endpoint when captured, mock/live mode, and gateway/direct execution. The `unsupported` status describes an explicitly unrepresentable feature or response block. A `fail` records an assertion, provider, protocol, or transport failure. The default CLI exits with status 1 for failures. Use the report to decide whether an explicit unsupported result is acceptable for the deployment.

## Native probes

```sh
llm-lab native probe openai compact --model YOUR_SUPPORTED_MODEL --execute
llm-lab native probe anthropic compact --model YOUR_SUPPORTED_BETA_MODEL --execute
llm-lab native probe openai submit --model YOUR_BATCH_MODEL --execute
llm-lab native probe openai status --batch-id YOUR_BATCH_ID --execute
llm-lab native probe openai results --batch-id YOUR_BATCH_ID --execute
llm-lab native probe openai cancel --batch-id YOUR_BATCH_ID --execute
```

For Anthropic batches, replace `openai` with `anthropic` and use an Anthropic model and batch ID. Native submissions can incur charges and take hours. The native client leaves submission retries disabled and preserves per-item outcomes by custom ID. Use `--gateway-url` only for OpenAI when testing a specifically configured LiteLLM native route. By default the native client calls the provider directly. [LiteLLM batch provider list](https://docs.litellm.ai/docs/batches#supported-providers), [OpenAI batch guide](https://developers.openai.com/api/docs/guides/batch), [Anthropic batch guide](https://platform.claude.com/docs/en/build-with-claude/batch-processing)

## MCP follow-on

The research covers LiteLLM's MCP gateway, OAuth discovery and PKCE, upstream credentials, and MCP access control. A future suite can run a deterministic local tool server and assert `tools/list`, `tools/call`, valid and expired authorization, and one tool-call-to-tool-result round trip. MCP execution, tenant isolation, and multi-step agent workflows are outside this release. [LiteLLM MCP authentication](https://docs.litellm.ai/docs/mcp_oauth), [MCP authorization spec](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization)
