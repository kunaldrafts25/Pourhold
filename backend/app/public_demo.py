"""Isolated, anonymous browser workspaces for the public fictional demo."""

from __future__ import annotations

import asyncio
import os
import time
from collections import deque
from dataclasses import dataclass, replace
from secrets import token_urlsafe

from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse, Response
from starlette.types import ASGIApp, Receive, Scope, Send

from backend.app.config import Settings, VoiceMode
from backend.app.domain import PourHoldService
from backend.app.sqlite_store import SQLiteStore

_COOKIE = "pourhold_workspace"
_IDLE_SECONDS = 45 * 60
_MAX_WORKSPACES = 64
_VOICE_SECONDS = 120
_VOICE_CONCURRENT = 3
_VOICE_PER_WORKSPACE = 6
_VOICE_PER_DAY = 60


@dataclass
class Workspace:
    service: PourHoldService
    expires_at: float
    in_use: int = 0
    voice_calls: int = 0
    voice_active: bool = False


class PublicDemo:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.workspaces: dict[str, Workspace] = {}
        self.voice_starts: deque[float] = deque()
        self.voice_active = 0

    def visit(self, cookie: str | None, *, create: bool) -> tuple[str | None, Workspace | None]:
        now = time.monotonic()
        for key, workspace in list(self.workspaces.items()):
            if workspace.expires_at <= now and not workspace.in_use:
                workspace.service.store.close()
                del self.workspaces[key]
        workspace = self.workspaces.get(cookie or "")
        if workspace is None and create and len(self.workspaces) < _MAX_WORKSPACES:
            store = SQLiteStore(":memory:")
            try:
                store.initialize()
                store.seed_if_empty("standard")
            except Exception:
                store.close()
                raise
            cfg = replace(
                self.settings, caller_token=token_urlsafe(32),
                dispatcher_token=token_urlsafe(32), enterprise_service_token=token_urlsafe(32),
            )
            cookie = token_urlsafe(32)
            workspace = Workspace(PourHoldService(store=store, settings=cfg), now + _IDLE_SECONDS)
            self.workspaces[cookie] = workspace
        if workspace is not None:
            workspace.expires_at = now + _IDLE_SECONDS
        return cookie, workspace

    def begin_voice(self, workspace: Workspace) -> VoiceMode | None:
        if workspace.voice_active:
            return None
        now = time.monotonic()
        mode = workspace.service.settings.voice_mode
        if mode == "gemini":
            while self.voice_starts and self.voice_starts[0] <= now - 86400:
                self.voice_starts.popleft()
            if (workspace.voice_calls >= _VOICE_PER_WORKSPACE
                or self.voice_active >= _VOICE_CONCURRENT or len(self.voice_starts) >= _VOICE_PER_DAY):
                mode = "simulated"
            else:
                self.voice_starts.append(now)
                workspace.voice_calls += 1
                self.voice_active += 1
        workspace.voice_active = True
        return mode

    def end_voice(self, workspace: Workspace, mode: VoiceMode) -> None:
        workspace.voice_active = False
        if mode == "gemini":
            self.voice_active -= 1

    def close(self) -> None:
        for workspace in self.workspaces.values():
            workspace.service.store.close()
        self.workspaces.clear()


class PublicDemoMiddleware:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        path = scope.get("path", "")
        http_api = scope["type"] == "http" and path.startswith("/api/") and path != "/api/health"
        voice = scope["type"] == "websocket" and path == "/ws/voice"
        if not http_api and not voice:
            await self.app(scope, receive, send)
            return
        demo: PublicDemo | None = scope["app"].state.public_demo
        if demo is None:
            await self.app(scope, receive, send)
            return
        connection = HTTPConnection(scope)
        old_cookie = connection.cookies.get(_COOKIE)
        can_create = path == "/api/auth/demo-token" and scope.get("method") == "POST"
        cookie, workspace = demo.visit(old_cookie, create=can_create)
        if workspace is None or cookie is None:
            if voice:
                await send({"type": "websocket.close", "code": 4401, "reason": "Refresh to open a demo workspace."})
            else:
                await JSONResponse(
                    status_code=429 if can_create else 401,
                    content={"code": "DEMO_WORKSPACE_UNAVAILABLE", "message": "Refresh to open a demo workspace."},
                )(scope, receive, send)
            return

        scope.setdefault("state", {})["public_workspace"] = workspace
        workspace.in_use += 1
        try:
            if voice:
                await self.app(scope, receive, send)
                return

            async def respond(message) -> None:
                if message["type"] == "http.response.start" and cookie != old_cookie:
                    response = Response()
                    response.set_cookie(
                        _COOKIE, cookie, httponly=True, samesite="lax",
                        secure=scope.get("scheme") == "https" or bool(os.getenv("K_SERVICE")),
                    )
                    message.setdefault("headers", []).extend(
                        (key, value) for key, value in response.raw_headers if key == b"set-cookie"
                    )
                await send(message)

            await self.app(scope, receive, respond)
        finally:
            workspace.in_use -= 1


async def run_public_voice(handler, websocket, workspace: Workspace) -> None:
    demo: PublicDemo = websocket.app.state.public_demo
    mode = demo.begin_voice(workspace)
    if mode is None:
        await websocket.accept()
        await websocket.send_json({
            "type": "error", "code": "DEMO_VOICE_BUSY",
            "message": "A caller session is already connected for this browser workspace.",
        })
        await websocket.close(code=4429)
        return
    try:
        service = workspace.service
        if mode != service.settings.voice_mode:
            service = PourHoldService(store=service.store, settings=replace(service.settings, voice_mode=mode))
        async with asyncio.timeout(_VOICE_SECONDS):
            await handler(websocket, service)
    except TimeoutError:
        try:
            await websocket.close(code=1000, reason="Demo voice session ended. Connect voice to continue.")
        except RuntimeError:
            pass
    finally:
        demo.end_voice(workspace, mode)
