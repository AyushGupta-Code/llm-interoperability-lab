FROM python:3.11.18-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1
COPY --from=ghcr.io/astral-sh/uv:0.13.8 /uv /usr/local/bin/uv
WORKDIR /app
ENV PATH="/app/.venv/bin:$PATH" PYTHONUNBUFFERED=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock README.md LICENSE ./
RUN uv sync --locked --no-dev --extra server --no-install-project
COPY src ./src
RUN uv sync --locked --no-dev --extra server --no-editable
COPY alembic.ini ./
COPY migrations ./migrations
USER 65532:65532
CMD ["uvicorn", "llm_lab.api:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
