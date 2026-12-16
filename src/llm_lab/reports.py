"""Render human-readable compatibility results from the typed report."""

from .models import Report


def markdown(report: Report) -> str:
    """Render a Markdown table with one row per observed case."""

    def cell(value: object) -> str:
        return (
            str(value)
            .replace("\\", "\\\\")
            .replace("|", "\\|")
            .replace("\r", " ")
            .replace("\n", " ")
        )

    static = [
        "# Compatibility report",
        "",
        f"Run `{report.id}` at {report.created_at}.",
        "",
        "| Provider | Model | API | Endpoint | Upstream | Mode | Execution | Feature | Expected | Observed | Status | ms | Failure |",
        "| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | ---: | --- |",
    ]
    for row in report.results:
        values = (
            row.provider,
            row.model,
            row.dialect,
            row.endpoint,
            row.upstream_endpoint or "—",
            row.mode,
            row.execution,
            row.feature,
            row.expected,
            row.observed,
            row.status,
            row.latency_ms,
            row.failure or "—",
        )
        static.append("| " + " | ".join(cell(value) for value in values) + " |")
    return "\n".join(static) + "\n"
