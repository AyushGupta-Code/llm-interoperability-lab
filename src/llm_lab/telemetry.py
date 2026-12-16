"""Prometheus metrics with bounded labels."""

import logging

from prometheus_client import Counter, Histogram

ATTEMPTS = Counter("lab_provider_attempts_total", "HTTP attempts", ["dialect", "outcome"])
RESULTS = Counter("lab_compatibility_total", "Compatibility results", ["dialect", "status", "mode"])
LATENCY = Histogram(
    "lab_request_seconds", "End-to-end provider request latency", ["dialect", "mode"]
)
TOKENS = Counter("lab_tokens_total", "Observed token usage", ["dialect", "direction", "mode"])
CACHE = Counter("lab_redis_operations_total", "Redis lookups", ["operation", "outcome"])


def cost_usd(
    input_tokens: int, output_tokens: int, rates_per_million: tuple[float, float]
) -> float:
    """Estimate costs using explicitly supplied uncached input/output rates."""
    return (input_tokens * rates_per_million[0] + output_tokens * rates_per_million[1]) / 1_000_000


def configure_logging() -> None:
    """Emit Lab log records to stderr in standalone application processes."""
    logger = logging.getLogger("llm_lab")
    if logger.handlers:
        return
    handler = logging.StreamHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False
