"""Measure paired loopback requests through and around LiteLLM."""

import platform
import statistics
import time
from uuid import uuid4

from .adapters import Wire
from .models import Dialect
from .suite import ROUTES, probe_request
from .transport import Gateway


def percentiles(samples: list[float]) -> dict[str, float]:
    """Return inclusive interpolated quantiles in milliseconds."""
    ordered = statistics.quantiles(samples, n=100, method="inclusive")
    return {f"p{value}": round(ordered[value - 1], 3) for value in (50, 95, 99)}


async def measure(gateway: Gateway, direct: Gateway, samples: int, warmups: int) -> Wire:
    """Alternate matched serial requests to one deterministic provider fixture."""
    if not 2 <= samples <= 10_000 or not 0 <= warmups <= 1000:
        raise ValueError("Invalid sample or warm-up count")
    route = ROUTES[0]
    request = probe_request(route, "text", uuid4().hex, live=True)
    upstream = request.model_copy(update={"model": "gpt-4.1-mini"})
    through, around = [], []
    for index in range(warmups + samples):
        durations = []
        targets = [(gateway, request), (direct, upstream)]
        if index % 2:
            targets.reverse()
        for target, body in targets:
            start = time.perf_counter_ns()
            response = await target.execute(Dialect.CHAT, body, uuid4().hex)
            if response.reply.finish != "stop":
                raise RuntimeError("Unexpected fixture result in benchmark")
            durations.append((time.perf_counter_ns() - start) / 1_000_000)
        if index >= warmups:
            if index % 2:
                durations.reverse()
            through.append(durations[0])
            around.append(durations[1])
    return {
        "mode": "deterministic HTTP fixture",
        "samples_per_path": samples,
        "warmups_per_path": warmups,
        "concurrency": 1,
        "platform": platform.platform(),
        "python": platform.python_version(),
        "gateway_round_trip_ms": percentiles(through),
        "direct_round_trip_ms": percentiles(around),
        "paired_gateway_delta_ms": percentiles(
            [a - b for a, b in zip(through, around, strict=True)]
        ),
    }
