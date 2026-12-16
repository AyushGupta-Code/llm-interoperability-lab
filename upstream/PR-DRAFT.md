# Preserve tool-call finish when Responses completion explicitly omits streamed output

## Summary

The Responses-to-Chat iterator emits the tool-call deltas correctly. Its terminal translator checks only the output items in the completion envelope, so an explicit empty output array produces `finish_reason: stop` after a delivered tool call.

Use the existing per-stream tool-call index when the terminal response explicitly contains an empty output array. Keep incomplete finish-reason mapping and the behavior of completion events without a response envelope. Add cases for standard functions, custom tools, populated output, text-only completion, and length termination.

## Verification

- On v1.113.5, the new standard-function and custom-tool regressions both fail on the final finish reason. The four controls pass.
- On the local branch, all 472 tests passed across the relevant upstream transformation suites, including the six new cases.

Related to [#50530](https://github.com/BerriAI/litellm/issues/50530). Existing proposed fixes [#50537](https://github.com/BerriAI/litellm/pull/50537) and [#53890](https://github.com/BerriAI/litellm/pull/53890) cover overlapping behavior. This patch isolates the explicit empty-array case and is available as regression evidence for those contributions.
