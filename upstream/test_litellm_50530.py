import pytest
from litellm.completion_extras.litellm_responses_transformation.transformation import (
    OpenAiResponsesToChatCompletionStreamIterator,
)


@pytest.mark.parametrize(
    "item_type,field,event_type,value",
    [
        (
            "function_call",
            "arguments",
            "response.function_call_arguments.delta",
            '{"text":"hello"}',
        ),
        ("custom_tool_call", "input", "response.custom_tool_call_input.delta", "hello"),
    ],
)
@pytest.mark.parametrize("empty_output", [True, False])
def test_completed_stream_preserves_delivered_tool_call(
    item_type, field, event_type, value, empty_output
):
    iterator = OpenAiResponsesToChatCompletionStreamIterator(
        streaming_response=iter(()), sync_stream=True
    )
    item = {"type": item_type, "id": "fc_demo", "call_id": "call_demo", "name": "echo", field: ""}
    done = {**item, field: value}
    events = [
        {"type": "response.output_item.added", "output_index": 0, "item": item},
        {"type": event_type, "output_index": 0, "item_id": item["id"], "delta": value},
        {"type": "response.output_item.done", "output_index": 0, "item": done},
        {
            "type": "response.completed",
            "response": {
                "id": "resp_demo",
                "status": "completed",
                "output": [] if empty_output else [done],
            },
        },
    ]
    chunks = [iterator.chunk_parser(event) for event in events]
    assert any(choice.delta.tool_calls for chunk in chunks[:-1] for choice in chunk.choices)
    assert chunks[-1].choices[0].finish_reason == "tool_calls"


@pytest.mark.parametrize(
    "terminal,reason,expected",
    [
        ("response.completed", None, "stop"),
        ("response.incomplete", "max_output_tokens", "length"),
    ],
)
def test_empty_terminal_output_preserves_other_finish_reasons(terminal, reason, expected):
    iterator = OpenAiResponsesToChatCompletionStreamIterator(
        streaming_response=iter(()), sync_stream=True
    )
    if reason:
        iterator.chunk_parser(
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "type": "function_call",
                    "id": "fc_demo",
                    "call_id": "call_demo",
                    "name": "echo",
                    "arguments": "",
                },
            }
        )
    chunk = iterator.chunk_parser(
        {
            "type": terminal,
            "response": {
                "id": "resp_demo",
                "output": [],
                "incomplete_details": {"reason": reason} if reason else None,
            },
        }
    )
    assert chunk.choices[0].finish_reason == expected
