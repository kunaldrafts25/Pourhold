"""Agent Runtime entry point with an isolated one-shot dispatcher handoff."""

from collections.abc import AsyncIterator
from typing import Any

from google.adk.runners import InMemoryRunner
from google.genai import types
from vertexai.agent_engines import AdkApp

from .agent import root_agent


class PourHoldRuntime(AdkApp):
    def register_operations(self) -> dict[str, list[str]]:
        operations = super().register_operations()
        operations["async_stream"].append("async_stream_handoff")
        return operations

    async def async_stream_handoff(self, *, user_id: str, message: str) -> AsyncIterator[dict[str, Any]]:
        """Run a fresh read-only review without requiring persistent ADK chat session access."""
        runner = InMemoryRunner(agent=root_agent, app_name="pourhold_handoff")
        session = await runner.session_service.create_session(app_name=runner.app_name, user_id=user_id)
        content = types.Content(role="user", parts=[types.Part(
            text=message + "\nUse short plain-text sentences. Put the latest verified receipt and its outcome first."
        )])
        async for event in runner.run_async(user_id=user_id, session_id=session.id, new_message=content):
            yield event.model_dump(mode="json", exclude_none=True)


app = PourHoldRuntime(agent=root_agent, enable_tracing=False)
