"""Explicit native provider probes, separate from application-level batch processing."""

import json
import re
from dataclasses import dataclass
from typing import Literal

import httpx

from .adapters import ProtocolError, Wire, normalize_error
from .transport import ProviderError

Provider = Literal["openai", "anthropic"]
OPAQUE_ID = re.compile(r"^[A-Za-z0-9_=-]+$")


@dataclass(frozen=True)
class Native:
    client: httpx.AsyncClient
    url: str
    provider: Provider
    token: str
    gateway: bool = False

    @property
    def headers(self) -> dict[str, str]:
        auth = {"Authorization": f"Bearer {self.token}"}
        if self.provider == "anthropic":
            auth = {"x-api-key": self.token} if not self.gateway else auth
            auth["anthropic-version"] = "2023-06-01"
        return auth

    async def _http(
        self,
        method: str,
        path: str,
        *,
        body: Wire | None = None,
        content: bytes | None = None,
        anthropic_beta: str | None = None,
    ) -> httpx.Response:
        files = (
            {"file": ("requests.jsonl", content, "application/jsonl")}
            if content is not None
            else None
        )
        headers = self.headers
        if anthropic_beta:
            headers["anthropic-beta"] = anthropic_beta
        response = await self.client.request(
            method,
            self.url.rstrip("/") + path,
            headers=headers,
            json=body,
            data={"purpose": "batch"} if files else None,
            files=files,
        )
        if response.is_error:
            try:
                error = response.json()
            except ValueError:
                error = {"message": response.text[:500]}
            if not isinstance(error, dict):
                error = {"message": str(error)[:500]}
            raise ProviderError(normalize_error(response.status_code, error))
        return response

    @staticmethod
    def _object(response: httpx.Response) -> Wire:
        try:
            body = response.json()
        except ValueError as exc:
            raise ProtocolError("Native response is not valid JSON") from exc
        if not isinstance(body, dict):
            raise ProtocolError("Native response is not an object")
        return body

    @staticmethod
    def _id(value: object) -> str:
        if not isinstance(value, str) or not OPAQUE_ID.fullmatch(value):
            raise ProtocolError("Invalid native resource identifier")
        return value

    async def compact_and_replay(self, model: str) -> Wire:
        """Request native compaction and replay the returned provider state unmodified."""
        if self.provider == "anthropic":
            return await self._anthropic_compact(model)
        instructions = "Remember that the fictional project codename is TUNDRA."
        history = [
            {"role": "user", "content": instructions},
            {"role": "assistant", "content": "I will remember the codename."},
        ]
        compact = self._object(
            await self._http(
                "POST", "/v1/responses/compact", body={"model": model, "input": history}
            )
        )
        output = compact.get("output")
        if not isinstance(output, list) or not any(
            isinstance(item, dict)
            and item.get("type") == "compaction"
            and item.get("encrypted_content")
            for item in output
        ):
            raise ProtocolError("No opaque compaction item returned")
        followup = {"role": "user", "content": "Reply with only the fictional project codename."}
        return self._object(
            await self._http(
                "POST",
                "/v1/responses",
                body={
                    "model": model,
                    "input": [*output, followup],
                    "max_output_tokens": 128,
                },
            )
        )

    async def _anthropic_compact(self, model: str) -> Wire:
        if self.gateway:
            raise ValueError("Use the direct provider API for Anthropic on-demand compaction")
        beta = "compact-2026-09-04"
        history = [
            {"role": "user", "content": "Remember the fictional project codename TUNDRA."},
            {"role": "assistant", "content": "I will remember the codename."},
        ]
        compact = self._object(
            await self._http(
                "POST",
                "/v1/messages",
                anthropic_beta=beta,
                body={
                    "model": model,
                    "messages": history,
                    "max_tokens": 4096,
                    "compaction": {"type": "summarize"},
                },
            )
        )
        content = compact.get("content")
        if (
            compact.get("stop_reason") != "compaction"
            or not isinstance(content, list)
            or len(content) != 1
            or not isinstance(content[0], dict)
            or content[0].get("type") != "compaction"
            or not content[0].get("signature")
        ):
            raise ProtocolError("No signed Anthropic compaction block returned")
        return self._object(
            await self._http(
                "POST",
                "/v1/messages",
                anthropic_beta=beta,
                body={
                    "model": model,
                    "max_tokens": 128,
                    "messages": [
                        {"role": "assistant", "content": content},
                        {
                            "role": "user",
                            "content": "Reply with only the fictional project codename.",
                        },
                    ],
                },
            )
        )

    @property
    def _batches(self) -> str:
        return "/v1/batches" if self.provider == "openai" else "/v1/messages/batches"

    async def submit(self, model: str, prompts: dict[str, str]) -> Wire:
        """Submit a small provider-native batch. This operation can incur charges."""
        if not 1 <= len(prompts) <= 20 or any(
            not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", key) for key in prompts
        ):
            raise ValueError("Supply 1–20 prompts with distinct provider-safe correlation IDs")
        if self.provider == "openai":
            lines = [
                {
                    "custom_id": key,
                    "method": "POST",
                    "url": "/v1/chat/completions",
                    "body": {
                        "model": model,
                        "messages": [{"role": "user", "content": prompt}],
                        "max_completion_tokens": 64,
                    },
                }
                for key, prompt in prompts.items()
            ]
            file = self._object(
                await self._http(
                    "POST",
                    "/v1/files",
                    content=("\n".join(json.dumps(line) for line in lines) + "\n").encode(),
                )
            )
            body: Wire = {
                "input_file_id": self._id(file.get("id")),
                "endpoint": "/v1/chat/completions",
                "completion_window": "24h",
            }
        else:
            body = {
                "requests": [
                    {
                        "custom_id": key,
                        "params": {
                            "model": model,
                            "max_tokens": 64,
                            "messages": [{"role": "user", "content": prompt}],
                        },
                    }
                    for key, prompt in prompts.items()
                ]
            }
        return self._object(await self._http("POST", self._batches, body=body))

    async def status(self, batch_id: str) -> Wire:
        return self._object(await self._http("GET", f"{self._batches}/{self._id(batch_id)}"))

    async def cancel(self, batch_id: str) -> Wire:
        return self._object(
            await self._http("POST", f"{self._batches}/{self._id(batch_id)}/cancel")
        )

    async def results(self, batch_id: str) -> dict[str, Wire]:
        """Fetch available JSONL output and error files, indexed by custom_id."""
        route = f"{self._batches}/{self._id(batch_id)}"
        if self.provider == "anthropic":
            paths = [f"{route}/results"]
        else:
            batch = await self.status(batch_id)
            paths = [
                f"/v1/files/{self._id(batch[key])}/content"
                for key in ("output_file_id", "error_file_id")
                if batch.get(key)
            ]
            if not paths and batch.get("status") not in {
                "completed",
                "cancelled",
                "failed",
                "expired",
            }:
                raise ProtocolError("Native batch results are not yet available")
        results: dict[str, Wire] = {}
        for path in paths:
            response = await self._http("GET", path)
            for line in response.text.splitlines():
                if not line.strip():
                    continue
                try:
                    row = json.loads(line)
                except ValueError as exc:
                    raise ProtocolError("Native batch contains invalid JSONL") from exc
                key = row.get("custom_id") if isinstance(row, dict) else None
                if not isinstance(key, str) or key in results:
                    raise ProtocolError("Native batch result has a missing or duplicate custom_id")
                results[key] = row
        return results
