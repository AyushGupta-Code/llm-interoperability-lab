# LiteLLM issue #50530

LiteLLM 1.113.5 at `ebe477db33621b20f16c2f4c99522e01242cd334` reproduces the wrong finish reason with deterministic Responses events. The bridge streams the tool call, then reports `stop` when `response.completed.response.output` is an explicit empty array. Both standard function calls and custom tool calls reproduce the behavior. The terminal branch on upstream main at `210d599921bb6009b51886d8a96e6838cb8eb4e6` used the same finish-reason condition on December 16, 2026. [Issue #50530](https://github.com/BerriAI/litellm/issues/50530), [offending code at v1.113.5](https://github.com/BerriAI/litellm/blob/v1.113.5/litellm/completion_extras/litellm_responses_transformation/transformation.py#L2677)

The issue has two open proposed fixes. This local proposal records the regression tests and narrows the change to explicit empty output. An existing upstream test expects the historical result for a completion event without a nested response object. The narrower condition preserves that behavior. [PR #50537](https://github.com/BerriAI/litellm/pull/50537), [PR #53890](https://github.com/BerriAI/litellm/pull/53890)

## Reproduce

Use an isolated Python 3.11 environment and run outside a LiteLLM source checkout when testing the published wheel.

```sh
uv venv /tmp/litellm-50530 --python 3.11
uv pip install --python /tmp/litellm-50530/bin/python 'litellm==1.113.5' 'pytest==9.0.2'
LITELLM_LOCAL_MODEL_COST_MAP=True /tmp/litellm-50530/bin/pytest -q upstream/test_litellm_50530.py
```

The release yields two failures and four passes. Each failing case emits a tool-call delta and then terminates with `stop`. The populated-output controls yield `tool_calls`, plain empty output yields `stop`, and incomplete output preserves its length mapping.

## Apply locally

Clone LiteLLM into a separate directory, create a branch from `v1.113.5`, and apply [the patch](50530.patch). Follow the upstream contribution guide to provide its Rust extension and test dependencies when testing a source checkout. Local verification copied the matching native extension from the published wheel into the temporary checkout. The patch applies to LiteLLM files under their upstream license. [LiteLLM contribution guide](https://docs.litellm.ai/docs/extras/contributing_code)

```sh
git clone --branch v1.113.5 --depth 1 https://github.com/BerriAI/litellm.git /tmp/litellm-source
git -C /tmp/litellm-source switch -c fix/responses-empty-output-tool-finish
git -C /tmp/litellm-source apply "$PWD/upstream/50530.patch"
```

The [draft description](PR-DRAFT.md) is for local review. The report and patch were prepared without posting to GitHub.

The local branch is `fix/responses-empty-output-tool-finish` at commit `5ce0477f`. The regression and relevant upstream transformation suites passed **472 tests** after the patch.

```sh
LITELLM_LOCAL_MODEL_COST_MAP=True python -m pytest -q \
  tests/unit/completion_extras/litellm_responses_transformation/ \
  tests/unit/completion_extras/test_litellm_responses_transformation_transformation.py
```
