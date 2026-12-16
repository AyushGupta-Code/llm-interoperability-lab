"""Local compatibility suite, report export, and provider probes."""

import asyncio
import json
import os
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Annotated, Literal
from uuid import uuid4

import httpx
import typer

from .adapters import ProtocolError, Wire
from .benchmark import measure
from .models import Dialect, Report
from .native import Native
from .reports import markdown
from .suite import CASES, FEATURES, Case, Route, Runner
from .transport import Gateway, ProviderError

app = typer.Typer(no_args_is_help=True)
native_app = typer.Typer(no_args_is_help=True)
app.add_typer(native_app, name="native")

GatewayURL = Annotated[str, typer.Option(envvar="LAB_GATEWAY_URL")]
OpenAIFixture = Annotated[str, typer.Option(envvar="LAB_OPENAI_FIXTURE")]
AnthropicFixture = Annotated[str, typer.Option(envvar="LAB_ANTHROPIC_FIXTURE")]


@app.command()
def cases() -> None:
    """List the deterministic compatibility cases."""
    for case in CASES.values():
        typer.echo(f"{case.id}\t{case.expected}")


@app.command()
def run(
    case: Annotated[list[str] | None, typer.Option()] = None,
    gateway_url: GatewayURL = "http://localhost:4000",
    openai_fixture: OpenAIFixture = "http://localhost:8081",
    anthropic_fixture: AnthropicFixture = "http://localhost:8082",
    output: Path = Path("reports"),
) -> None:
    """Run deterministic probes and write JSON and Markdown reports."""
    chosen = case or list(CASES)
    invalid = [name for name in chosen if name not in CASES]
    if invalid:
        raise typer.BadParameter(f"Unknown case IDs: {', '.join(invalid)}")

    async def execute() -> Report:
        async with httpx.AsyncClient() as client:
            gateway = Gateway(client, gateway_url, os.getenv("LITELLM_MASTER_KEY"))
            return await Runner(gateway, openai_fixture, anthropic_fixture).run(
                [CASES[name] for name in chosen]
            )

    report = asyncio.run(execute())
    output.mkdir(exist_ok=True, parents=True)
    (output / "compatibility.json").write_text(report.model_dump_json(indent=2) + "\n")
    (output / "compatibility.md").write_text(markdown(report))
    counts = {
        status: sum(row.status == status for row in report.results)
        for status in ("pass", "fail", "unsupported")
    }
    typer.echo(json.dumps({"report": str(output / "compatibility.json"), **counts}))
    if counts["fail"]:
        raise typer.Exit(1)


@app.command()
def live(
    model: str,
    provider: str,
    dialect: Dialect,
    feature: str = "text",
    input_rate: Annotated[float | None, typer.Option(min=0)] = None,
    output_rate: Annotated[float | None, typer.Option(min=0)] = None,
    execute: bool = False,
    gateway_url: GatewayURL = "http://localhost:4000",
) -> None:
    """Opt in to a live inference probe on a configured model alias."""
    if not execute:
        raise typer.BadParameter("Use --execute to opt in to provider inference")
    if provider not in {"openai", "anthropic", "ollama"} or feature not in FEATURES:
        raise typer.BadParameter("Select a documented provider and feature")

    if (input_rate is None) != (output_rate is None):
        raise typer.BadParameter("Provide both costs per million tokens")
    prices = (
        {model: (input_rate, output_rate)}
        if input_rate is not None and output_rate is not None
        else {}
    )

    async def probe() -> None:
        async with httpx.AsyncClient() as client:
            gateway = Gateway(client, gateway_url, os.getenv("LITELLM_MASTER_KEY"))
            route = Route("live", provider, model, dialect, dialect)
            result = await Runner(gateway, "", "", prices=prices).observe(
                Case(route, feature, FEATURES[feature]), live=True
            )
            typer.echo(result.model_dump_json(indent=2))
            if result.status == "fail":
                raise typer.Exit(1)

    asyncio.run(probe())


@app.command()
def benchmark(
    gateway_url: GatewayURL = "http://localhost:4000",
    openai_fixture: OpenAIFixture = "http://localhost:8081",
    samples: Annotated[int, typer.Option(min=2, max=10_000)] = 200,
    warmups: Annotated[int, typer.Option(min=0, max=1000)] = 20,
) -> None:
    """Compare serial direct-fixture and gateway round trips."""

    async def execute() -> None:
        async with httpx.AsyncClient() as client:
            result = await measure(
                Gateway(client, gateway_url, os.getenv("LITELLM_MASTER_KEY")),
                Gateway(client, openai_fixture),
                samples,
                warmups,
            )
            typer.echo(json.dumps(result, indent=2))

    asyncio.run(execute())


@native_app.command()
def probe(
    provider: str,
    operation: str,
    model: str = "",
    batch_id: str = "",
    execute: bool = False,
    gateway_url: Annotated[str | None, typer.Option(envvar="LAB_NATIVE_GATEWAY_URL")] = None,
) -> None:
    """Exercise native compact, submit, status, cancel, or results."""
    if not execute or provider not in {"openai", "anthropic"}:
        raise typer.BadParameter("Choose openai or anthropic and pass --execute")
    if operation not in {"compact", "submit", "status", "cancel", "results"}:
        raise typer.BadParameter("Unknown native operation")
    if operation in {"compact", "submit"} and not model:
        raise typer.BadParameter("--model is required")
    if operation in {"status", "cancel", "results"} and not batch_id:
        raise typer.BadParameter("--batch-id is required")
    if provider == "anthropic" and gateway_url:
        raise typer.BadParameter("Use the direct provider API for Anthropic native probes")
    selected: Literal["openai", "anthropic"] = "openai" if provider == "openai" else "anthropic"
    key = "LITELLM_MASTER_KEY" if gateway_url else f"{selected.upper()}_API_KEY"
    token = os.getenv(key)
    if not token:
        raise typer.BadParameter(f"Set {key}")
    url = gateway_url or (
        "https://api.openai.com" if selected == "openai" else "https://api.anthropic.com"
    )

    async def request() -> None:
        async with httpx.AsyncClient(timeout=60) as client:
            native = Native(client, url, selected, token, gateway=bool(gateway_url))
            operations: dict[str, Callable[[], Awaitable[Wire]]] = {
                "compact": lambda: native.compact_and_replay(model),
                "submit": lambda: native.submit(model, {f"probe-{uuid4().hex}": "Reply with OK."}),
                "status": lambda: native.status(batch_id),
                "cancel": lambda: native.cancel(batch_id),
                "results": lambda: native.results(batch_id),
            }
            try:
                result = await operations[operation]()
            except (ProtocolError, ProviderError, httpx.HTTPError) as exc:
                typer.echo(str(exc), err=True)
                raise typer.Exit(1) from exc
            typer.echo(json.dumps(result, indent=2))

    asyncio.run(request())
