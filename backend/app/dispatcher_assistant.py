"""Read a fresh ADK review from Google Cloud Agent Runtime."""

from __future__ import annotations

import json
import re
from collections.abc import Iterable

import google.auth
import httpx
from google.auth.exceptions import GoogleAuthError
from google.auth.transport.requests import Request

from backend.app.models import PourHoldError

_RESOURCE = re.compile(
    r"projects/[a-z0-9-]+/locations/(?P<region>[a-z0-9-]+)/reasoningEngines/[0-9]+"
)


def valid_agent_runtime(resource: str) -> bool:
    return _RESOURCE.fullmatch(resource) is not None


def read_order_review(resource: str, *, order_id: str, actor_id: str) -> str:
    match = _RESOURCE.fullmatch(resource)
    if not match:
        raise PourHoldError(503, "ASSISTANT_UNAVAILABLE", "The dispatch assistant is unavailable.")

    region = match["region"]
    endpoint = f"https://{region}-aiplatform.googleapis.com/v1/{resource}:streamQuery"
    payload = {
        "class_method": "async_stream_handoff",
        "input": {
            "user_id": actor_id,
            "message": (
                f"Call get_workflow_trace for order {order_id} only. Give a dispatch shift handoff in "
                "at most 100 words. Include the current loads, any open decision and the latest "
                "applicable receipt. If there is no open decision or receipt, say so. "
                "Use the order trace only. Write plain text and omit URLs because the workspace displays the verified links."
            ),
        },
    }
    try:
        credentials, _ = google.auth.default(scopes=["https://www.googleapis.com/auth/cloud-platform"])
        headers: dict[str, str] = {}
        credentials.before_request(Request(), "POST", endpoint, headers)
        with httpx.stream("POST", endpoint, params={"alt": "sse"}, headers=headers, json=payload, timeout=70) as stream:
            stream.raise_for_status()
            return parse_order_review(stream.iter_lines(), order_id)
    except (GoogleAuthError, httpx.HTTPError, ValueError) as exc:
        raise PourHoldError(
            503, "ASSISTANT_UNAVAILABLE", "The review could not be generated. The order history is still available."
        ) from exc


def parse_order_review(lines: Iterable[str], order_id: str) -> str:
    grounded = False
    answer: list[str] = []
    for line in lines:
        # Agent Runtime can return NDJSON even when the SSE format is requested.
        payload_line = line.removeprefix("data:").strip()
        if not payload_line.startswith("{"):
            continue
        event = json.loads(payload_line)
        if event.get("error") or event.get("errorCode") or event.get("error_code"):
            raise ValueError("The agent reported an error.")
        for part in (event.get("content") or {}).get("parts", []):
            result = part.get("functionResponse") or part.get("function_response") or {}
            if result.get("name") == "get_workflow_trace":
                payload = result.get("response") or {}
                response_order = (payload.get("order") or {}).get("order_id")
                if payload.get("ok") is True and response_order == order_id:
                    grounded = True
            if grounded and part.get("text") and not part.get("thought"):
                answer.append(part["text"])
    text = "\n".join(answer).strip()
    if not grounded or not text:
        raise ValueError("The agent did not answer from the requested order trace.")
    return text[:2400]
