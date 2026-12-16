import os
from dataclasses import replace

import httpx
import pytest

from llm_lab.fixtures import app
from llm_lab.suite import CASES, Case, Runner
from llm_lab.transport import Gateway

CASES_LIST = list(CASES.values())
OFFLINE = [
    case
    for case in CASES_LIST
    if case.direct_fixture
    or (case.route.dialect == case.route.upstream and case.feature != "fallback")
]


@pytest.mark.parametrize("case", OFFLINE, ids=lambda case: case.id)
async def test_deterministic_contract(case: Case) -> None:
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app)) as client:
        runner = Runner(Gateway(client, "http://fixture"), "http://fixture", "http://fixture")
        result = await runner.observe(replace(case, direct_fixture=True))
    assert result.status == ("unsupported" if case.feature == "unknown_item" else "pass"), result


@pytest.mark.gateway
@pytest.mark.parametrize(
    "case", [case for case in CASES_LIST if not case.direct_fixture], ids=lambda case: case.id
)
async def test_litellm_wire(case: Case) -> None:
    gateway = os.getenv("LAB_TEST_GATEWAY")
    if not gateway:
        pytest.skip("Set LAB_TEST_GATEWAY for pinned gateway tests")
    async with httpx.AsyncClient() as client:
        runner = Runner(
            Gateway(client, gateway, os.getenv("LITELLM_MASTER_KEY")),
            os.getenv("LAB_OPENAI_FIXTURE", "http://localhost:8081"),
            os.getenv("LAB_ANTHROPIC_FIXTURE", "http://localhost:8082"),
        )
        result = await runner.observe(case)
    assert result.status == "pass", result
