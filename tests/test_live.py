"""Paid inference is opt-in and independent from fixture compatibility."""

import os

import httpx
import pytest

from llm_lab.models import Dialect
from llm_lab.suite import Case, Route, Runner
from llm_lab.transport import Gateway


@pytest.mark.live
@pytest.mark.parametrize(
    ("provider", "dialect"),
    [
        ("openai", Dialect.CHAT),
        ("openai", Dialect.RESPONSES),
        ("anthropic", Dialect.MESSAGES),
        ("ollama", Dialect.CHAT),
    ],
)
async def test_live_text_contract(provider: str, dialect: Dialect) -> None:
    alias = os.getenv(f"LAB_TEST_LIVE_{provider.upper()}")
    if os.getenv("LAB_TEST_LIVE") != "1" or not alias:
        pytest.skip("Set LAB_TEST_LIVE=1 and an explicit model alias for the provider")
    async with httpx.AsyncClient() as client:
        gateway = Gateway(
            client,
            os.getenv("LAB_GATEWAY_URL", "http://localhost:4000"),
            os.getenv("LITELLM_MASTER_KEY"),
            timeout=60,
        )
        route = Route("live", provider, alias, dialect, dialect)
        result = await Runner(gateway, "", "").observe(
            Case(route, "text", "Receive nonempty assistant text in the requested schema"),
            live=True,
        )
    assert result.status == "pass", result
