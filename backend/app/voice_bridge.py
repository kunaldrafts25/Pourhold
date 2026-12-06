"""WebSocket voice bridge supporting VOICE_MODE=simulated and VOICE_MODE=gemini."""

from __future__ import annotations

import asyncio
import base64
import binascii
import json
import logging
import time
from typing import Any

import anyio
from fastapi import WebSocket, WebSocketDisconnect
from google import genai
from google.genai import types
from pydantic import ValidationError

from backend.app.auth import extract_bearer_token, resolve_actor_from_token
from backend.app.domain import PourHoldService
from backend.app.hold_dialogue import HoldDialogue
from backend.app.models import (
    ActionProposalRecord,
    ActorContext,
    ConfirmHoldRequest,
    OrderView,
    PourHoldError,
    PrepareHoldRequest,
)
from backend.app.transcript_eval import (
    asks_for_eta, evaluate_confirmation, evaluate_hold_request, mentions_hold_request, mentions_order_status,
    order_clarification_answer, spoken_order_id,
)

logger = logging.getLogger(__name__)


def _safe_text(obj: Any) -> str:
    if obj is None:
        return ""
    if isinstance(obj, str):
        return obj
    if hasattr(obj, "text") and obj.text:
        return str(obj.text)
    return ""


async def _send_json(ws: WebSocket, payload: dict[str, Any]) -> None:
    await ws.send_text(json.dumps(payload, ensure_ascii=False))


def _order_status_message(order: OrderView, utterance: str) -> str:
    descriptions = []
    for load in order.loads:
        description = f"Load {load.load_seq} is {load.status.replace('_', ' ').lower()}"
        if load.truck_id:
            description += f" with simulator truck {load.truck_id}"
        if load.delivery_ticket_id:
            description += f" and simulator ticket {load.delivery_ticket_id}"
        descriptions.append(description)
    loads = ", ".join(descriptions) if descriptions else "No loads are recorded"
    if asks_for_eta(utterance):
        return f"{order.order_id}. {loads}. No live ETA is available."
    if "which" in utterance.lower() and mentions_hold_request(utterance):
        candidates = ", ".join(f"load {load.load_seq}" for load in order.loads
                               if load.status == "QUEUED" and not load.batch_started_at)
        return f"{order.order_id}. Queued and unbatched loads: {candidates}." if candidates else (
            f"{order.order_id}. No load is currently queued and unbatched."
        )
    return f"{order.order_id}. {loads}. Which load would you like to check or hold?"


def _build_gemini_tools(*, blocking: bool = False) -> list[types.Tool]:
    behavior = types.Behavior.BLOCKING if blocking else None
    return [
        types.Tool(
            function_declarations=[
                types.FunctionDeclaration(
                    name="get_order_status",
                    behavior=behavior,
                    description=(
                        "Read current orders and load statuses scoped to the authenticated caller. "
                        "Use this to inspect order IDs, load sequences, and whether Load 1 is IN_TRANSIT or Load 2 is QUEUED."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "order_id": types.Schema(
                                type=types.Type.STRING,
                                description="Optional order ID like RMC-417.",
                            )
                        },
                    ),
                ),
                types.FunctionDeclaration(
                    name="prepare_hold",
                    behavior=behavior,
                    description=(
                        "Validate a caller's hold request, resolve the unique scoped order and load, "
                        "and create a pending read-back proposal WITHOUT mutating any load. "
                        "Always read back the returned canonical_readback and ask for explicit confirmation."
                    ),
                ),
                types.FunctionDeclaration(
                    name="confirm_hold",
                    behavior=behavior,
                    description=(
                        "Commit the active offer only after the caller confirms the exact load number "
                        "in a new turn. Never call this if the caller hedged, negated, or changed targets."
                    ),
                    parameters=types.Schema(
                        type=types.Type.OBJECT,
                        properties={
                            "proposal_id": types.Schema(type=types.Type.STRING),
                            "revision": types.Schema(type=types.Type.INTEGER),
                            "operation_id": types.Schema(type=types.Type.STRING),
                        },
                        required=["proposal_id", "revision", "operation_id"],
                    ),
                ),
            ]
        )
    ]


_GEMINI_SYSTEM_INSTRUCTION = (
    "You are PourHold Voice Dispatch Assistant for ReadyMix Concrete site supervisors. "
    "Callers speak Hinglish (Hindi + English) from noisy concrete pour sites.\n"
    "STRICT SAFETY RULES:\n"
    "1. Never claim a load is HELD until confirm_hold returns outcome='COMMITTED'.\n"
    "2. For every hold request, including when only the order number is supplied, call prepare_hold after transcription. "
    "For status questions, call get_order_status. Never guess or invent a target, status, or next action. "
    "The order prefix RMC may be spoken letter by letter and digits may be spoken separately. "
    "When the backend asks for one missing field, accept an answer with just that order ID or load number. "
    "Call prepare_hold for that answer. Speak only what the backend tool returned, including refusals.\n"
    "3. When a caller corrects themselves mid-sentence (e.g. 'Dono load rok do -- nahi, first truck aa raha hai, sirf second load hold karo'), "
    "call prepare_hold after the input transcription, then speak ONLY the canonical_readback and wait for explicit confirmation.\n"
    "4. Only call confirm_hold after unambiguous affirmative confirmation of the exact load number. "
    "Never confirm on vague phrases like 'Haan dekh lenge', 'maybe', or negations.\n"
    "5. If confirm_hold returns BATCHING_STARTED or STALE_PROPOSAL, speak ONLY the returned refusal/escalation message cleanly and concisely in Hinglish.\n"
    "6. An interruption cancels the previous offer. When the caller restates or changes a hold request "
    "after interrupting, call prepare_hold again after the new transcription and read back the new offer. "
    "Do not reuse the earlier proposal ID or invent a read-back from memory. "
    "Do not repeat a failed tool call with guessed inputs. Run at most two tool calls before responding."
)


async def _authenticate_ws(
    websocket: WebSocket,
    service: PourHoldService,
) -> tuple[ActorContext, str | None] | None:
    """Authenticate WS via Authorization header or initial auth JSON frame."""
    header_token = extract_bearer_token(websocket.headers.get("authorization"))
    requested_session_id = websocket.query_params.get("session_id")

    if header_token:
        try:
            actor = resolve_actor_from_token(header_token, service.settings)
        except PourHoldError as exc:
            await websocket.close(code=4401, reason=exc.message[:120])
            return None
        if actor.role != "caller":
            await websocket.close(code=4403, reason="Only caller tokens can open /ws/voice.")
            return None
        return actor, requested_session_id

    # Wait for first frame to be {"type": "auth", "token": "...", "session_id": ...}
    try:
        raw = await asyncio.wait_for(websocket.receive_text(), timeout=10.0)
        msg = json.loads(raw)
    except Exception:
        await websocket.close(code=4401, reason="Authentication required.")
        return None

    if not isinstance(msg, dict) or msg.get("type") != "auth":
        await _send_json(
            websocket,
            {"type": "error", "code": "UNAUTHORIZED", "message": "First message must be auth."},
        )
        await websocket.close(code=4401, reason="First message must be auth.")
        return None

    try:
        actor = resolve_actor_from_token(msg.get("token"), service.settings)
    except PourHoldError as exc:
        await _send_json(
            websocket,
            {"type": "error", "code": exc.code, "message": exc.message},
        )
        await websocket.close(code=4401, reason=exc.message[:120])
        return None

    if actor.role != "caller":
        await _send_json(
            websocket,
            {
                "type": "error",
                "code": "FORBIDDEN",
                "message": "Only caller role is authorized for /ws/voice.",
            },
        )
        await websocket.close(code=4403, reason="Forbidden role.")
        return None

    session_id = msg.get("session_id", requested_session_id)
    if session_id is not None and not isinstance(session_id, str):
        await websocket.close(code=4400, reason="Invalid session ID.")
        return None
    return actor, session_id


async def _ensure_caller_session(
    service: PourHoldService,
    actor: ActorContext,
    requested_session_id: str | None,
) -> str:
    if requested_session_id:
        existing = await anyio.to_thread.run_sync(service.store.get_session, requested_session_id)
        if existing:
            await anyio.to_thread.run_sync(
                lambda: service.invalidate_session_proposals(
                    actor,
                    requested_session_id,
                    reason="RECONNECTED",
                    summary="Replacement WebSocket closed the previous session.",
                    mark_session_disconnected=True,
                )
            )
    created = await anyio.to_thread.run_sync(service.create_caller_session, actor)
    return created.session.session_id


async def _handle_explicit_confirm(
    websocket: WebSocket,
    service: PourHoldService,
    actor: ActorContext,
    session_id: str,
    msg: dict[str, Any],
    *,
    simulated: bool,
) -> None:
    t0 = time.perf_counter()
    try:
        req = ConfirmHoldRequest.model_validate(
            {
                "session_id": session_id,
                "proposal_id": msg.get("proposal_id"),
                "revision": msg.get("revision"),
                "operation_id": msg.get("operation_id"),
                "transcript": msg.get("transcript"),
                "explicit_confirm": True,
            },
            strict=True,
        )
    except ValidationError:
        await _send_json(websocket, {"type": "error", "code": "INVALID_CONFIRMATION", "message": "Invalid confirmation. Check the displayed offer and try again."})
        return
    try:
        res = await anyio.to_thread.run_sync(service.confirm_hold, actor, req)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        await _send_json(
            websocket,
            {
                "type": "hold_outcome",
                **res.model_dump(),
                "timing": {"confirm_to_commit_ms": elapsed_ms, "simulated": simulated},
            },
        )
        await _send_json(
            websocket,
            {
                "type": "assistant_transcript",
                "text": res.spoken_message,
            },
        )
        await _send_json(
            websocket,
            {
                "type": "latency_metric",
                "e2e_first_audio_ms": None,
                "confirm_to_commit_ms": elapsed_ms,
                "simulated": simulated,
            },
        )
    except PourHoldError as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if exc.code in ("BATCHING_STARTED", "STALE_PROPOSAL", "VERSION_CONFLICT", "INVALID_LOAD_STATUS"):
            await _send_json(
                websocket,
                {
                    "type": "hold_outcome",
                    **exc.payload,
                    "timing": {"confirm_to_commit_ms": elapsed_ms, "simulated": simulated},
                },
            )
        else:
            await _send_json(
                websocket,
                {
                    "type": "clarification_or_refusal",
                    **exc.payload,
                    "timing": {"confirm_to_commit_ms": elapsed_ms, "simulated": simulated},
                },
            )
        await _send_json(
            websocket,
            {"type": "assistant_transcript", "text": exc.spoken_message},
        )
        if exc.payload.get("eval_reason_code") == "NEGATED_CONFIRMATION":
            session = await anyio.to_thread.run_sync(service.store.get_session, session_id)
            await _send_json(websocket, {
                "type": "proposal_invalidated",
                "reason": "NEGATED_CONFIRMATION",
                "session": session.model_dump() if session else None,
                "message": exc.spoken_message,
            })


async def _handle_barge_in(
    websocket: WebSocket,
    service: PourHoldService,
    actor: ActorContext,
    session_id: str,
    reason: str,
) -> None:
    updated_session = await anyio.to_thread.run_sync(
        lambda: service.invalidate_session_proposals(
            actor,
            session_id,
            reason="BARGE_IN",
            summary=f"Voice barge-in ({reason}) cleared unconfirmed offer.",
        )
    )
    await _send_json(websocket, {"type": "audio_flush", "reason": "barge_in"})
    await _send_json(
        websocket,
        {
            "type": "proposal_invalidated",
            "reason": "BARGE_IN",
            "session": updated_session.model_dump() if updated_session else None,
            "message": "Speech interrupted — previous unconfirmed offer cleared.",
        },
    )


async def _run_simulated_loop(
    websocket: WebSocket,
    service: PourHoldService,
    actor: ActorContext,
    session_id: str,
) -> None:
    while True:
        frame = await websocket.receive()
        if frame.get("type") == "websocket.disconnect":
            break
        if frame.get("bytes") is not None:
            # In simulated mode, ignore raw PCM frames cleanly or acknowledge
            continue
        raw_text = frame.get("text")
        if not raw_text:
            continue
        try:
            msg = json.loads(raw_text)
            if not isinstance(msg, dict):
                raise ValueError("Expected object")
        except ValueError:
            await _send_json(
                websocket,
                {"type": "error", "code": "INVALID_JSON", "message": "Expected JSON WebSocket frame."},
            )
            continue

        msg_type = msg.get("type")
        if msg_type == "ping":
            await _send_json(websocket, {"type": "pong"})
            continue

        if msg_type == "partial_transcript":
            await _send_json(
                websocket,
                {
                    "type": "partial_transcript",
                    "speaker": "caller",
                    "text": str(msg.get("text") or ""),
                },
            )
            continue

        if msg_type == "barge_in":
            await _handle_barge_in(
                websocket,
                service,
                actor,
                session_id,
                str(msg.get("reason") or "caller_interrupted"),
            )
            continue

        if msg_type == "confirm_explicit":
            await _handle_explicit_confirm(
                websocket, service, actor, session_id, msg, simulated=True
            )
            continue

        if msg_type == "text_turn":
            text = msg.get("text")
            order_id = msg.get("order_id")
            if not isinstance(text, str) or (order_id is not None and not isinstance(order_id, str)):
                await _send_json(websocket, {"type": "error", "code": "INVALID_TURN", "message": "Expected text and an optional order ID."})
                continue
            utterance = text.strip()
            if not utterance:
                await _send_json(
                    websocket,
                    {"type": "error", "code": "EMPTY_TURN", "message": "Turn text cannot be empty."},
                )
                continue

            await _send_json(
                websocket,
                {"type": "final_transcript", "speaker": "caller", "text": utterance},
            )

            if mentions_order_status(utterance):
                try:
                    target = spoken_order_id(utterance) or order_id
                    status_payload: dict[str, Any] = {"type": "assistant_transcript"}
                    if target:
                        detail = await anyio.to_thread.run_sync(service.get_order_detail, actor, target)
                        message = _order_status_message(detail.order, utterance)
                        status_payload["order"] = detail.order.model_dump()
                    else:
                        listed = await anyio.to_thread.run_sync(service.list_orders, actor)
                        ids = ", ".join(order.order_id for order in listed.orders)
                        message = f"Which order? Orders at your site: {ids}." if ids else "No orders are available at your site."
                    await _send_json(websocket, {**status_payload, "text": message})
                except PourHoldError as exc:
                    await _send_json(websocket, {"type": "clarification_or_refusal", **exc.payload})
                continue

            t0 = time.perf_counter()
            sess = await anyio.to_thread.run_sync(service.store.get_session, session_id)
            active_prop = (
                await anyio.to_thread.run_sync(service.store.get_proposal, sess.active_proposal_id)
                if sess and sess.active_proposal_id
                else None
            )

            # Decide whether active proposal confirmation vs new/corrected hold request
            route_as_confirm = False
            if active_prop and active_prop.status == "PENDING_CONFIRM":
                eval_c = evaluate_confirmation(
                    utterance,
                    explicit_confirm=False,
                    target_order_id=active_prop.order_id,
                    target_load_seq=active_prop.load_seq,
                    target_site=actor.site_scope,
                )
                hold_intent = evaluate_hold_request(utterance)
                if eval_c.confirmed:
                    route_as_confirm = True
                elif hold_intent.status == "HOLD_SPECIFIED":
                    # Caller issued a new or corrected hold target -> supersede via prepare_hold
                    route_as_confirm = False
                elif eval_c.reason_code in ("NEGATED_CONFIRMATION", "AMBIGUOUS_OR_VAGUE_CONFIRMATION", "TARGET_MISMATCH"):
                    route_as_confirm = True

            if route_as_confirm and active_prop is not None:
                try:
                    res = await anyio.to_thread.run_sync(
                        service.confirm_hold,
                        actor,
                        ConfirmHoldRequest(
                            session_id=session_id,
                            proposal_id=active_prop.proposal_id,
                            revision=active_prop.revision,
                            operation_id=active_prop.operation_id,
                            transcript=utterance,
                            explicit_confirm=False,
                        ),
                    )
                    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                    await _send_json(
                        websocket,
                        {
                            "type": "hold_outcome",
                            **res.model_dump(),
                            "timing": {"confirm_to_commit_ms": elapsed_ms, "simulated": True},
                        },
                    )
                    await _send_json(
                        websocket, {"type": "assistant_transcript", "text": res.spoken_message}
                    )
                    await _send_json(
                        websocket,
                        {
                            "type": "latency_metric",
                            "e2e_first_audio_ms": elapsed_ms,
                            "confirm_to_commit_ms": elapsed_ms,
                            "simulated": True,
                        },
                    )
                except PourHoldError as exc:
                    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                    event_type = (
                        "hold_outcome"
                        if exc.code in ("BATCHING_STARTED", "STALE_PROPOSAL", "VERSION_CONFLICT", "INVALID_LOAD_STATUS")
                        else "clarification_or_refusal"
                    )
                    await _send_json(
                        websocket,
                        {
                            "type": event_type,
                            **exc.payload,
                            "timing": {"confirm_to_commit_ms": elapsed_ms, "simulated": True},
                        },
                    )
                    await _send_json(
                        websocket,
                        {"type": "assistant_transcript", "text": exc.spoken_message},
                    )
                    if exc.payload.get("eval_reason_code") == "NEGATED_CONFIRMATION":
                        refreshed = await anyio.to_thread.run_sync(service.store.get_session, session_id)
                        await _send_json(
                            websocket,
                            {
                                "type": "proposal_invalidated",
                                "reason": "NEGATED_CONFIRMATION",
                                "session": refreshed.model_dump() if refreshed else None,
                                "message": exc.spoken_message,
                            },
                        )
                continue

            # Otherwise treat as prepare_hold intent
            try:
                prep = await anyio.to_thread.run_sync(
                    service.prepare_hold,
                    actor,
                    PrepareHoldRequest(
                        session_id=session_id,
                        utterance=utterance,
                        order_id=order_id,
                    ),
                )
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                await _send_json(
                    websocket,
                    {
                        "type": "proposal_ready",
                        **prep.model_dump(),
                        "timing": {"e2e_first_audio_ms": elapsed_ms, "simulated": True},
                    },
                )
                await _send_json(
                    websocket,
                    {"type": "assistant_transcript", "text": prep.spoken_message},
                )
                await _send_json(
                    websocket,
                    {
                        "type": "latency_metric",
                        "e2e_first_audio_ms": elapsed_ms,
                        "confirm_to_commit_ms": None,
                        "simulated": True,
                    },
                )
            except PourHoldError as exc:
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                await _send_json(
                    websocket,
                    {
                        "type": "clarification_or_refusal",
                        **exc.payload,
                        "timing": {"e2e_first_audio_ms": elapsed_ms, "simulated": True},
                    },
                )
                await _send_json(
                    websocket,
                    {"type": "assistant_transcript", "text": exc.spoken_message},
                )


async def _run_gemini_loop(
    websocket: WebSocket,
    service: PourHoldService,
    actor: ActorContext,
    session_id: str,
    ready: dict[str, Any],
) -> None:
    settings = service.settings
    assert settings.gemini_configured and settings.gemini_live_model
    if settings.gemini_vertex_enabled:
        client = genai.Client(
            vertexai=True, project=settings.google_cloud_project,
            location=settings.google_cloud_location, http_options={"api_version": "v1"},
        )
    else:
        client = genai.Client(
            api_key=settings.gemini_api_key, vertexai=False,
            http_options={"api_version": "v1beta"},
        )
    live_config = types.LiveConnectConfig(
        response_modalities=["AUDIO"],
        system_instruction=_GEMINI_SYSTEM_INSTRUCTION,
        tools=_build_gemini_tools(blocking=settings.gemini_vertex_enabled),
        input_audio_transcription=types.AudioTranscriptionConfig(),
        realtime_input_config=types.RealtimeInputConfig(
            automatic_activity_detection=types.AutomaticActivityDetection(
                disabled=False,
            )
        ),
    )

    stop_event = asyncio.Event()
    stale_tool_ids: set[str] = set()
    dialogue = HoldDialogue()
    state: dict[str, Any] = {
        "latest_user_transcript": "",
        "t_end_of_turn": None,
        "first_audio_logged": False,
        "drop_provider_playback": False,
        "grounded_playback": False,
        "fallback_prompt": "",
        "voice_offer_candidate": None,
        "armed_voice_offer": None,
    }

    async with client.aio.live.connect(
        model=settings.gemini_live_model,
        config=live_config,
    ) as gemini_session:
        await _send_json(websocket, ready)

        async def _ws_to_gemini() -> None:
            try:
                while not stop_event.is_set():
                    frame = await websocket.receive()
                    if frame.get("type") == "websocket.disconnect":
                        stop_event.set()
                        break

                    if frame.get("bytes") is not None:
                        pcm_bytes = frame["bytes"]
                        if pcm_bytes:
                            await gemini_session.send_realtime_input(
                                audio=types.Blob(data=pcm_bytes, mime_type="audio/pcm;rate=16000")
                            )
                        continue

                    raw_text = frame.get("text")
                    if not raw_text:
                        continue
                    try:
                        msg = json.loads(raw_text)
                        if not isinstance(msg, dict):
                            raise ValueError("Expected object")
                    except ValueError:
                        await _send_json(websocket, {"type": "error", "code": "INVALID_JSON", "message": "Expected a JSON object."})
                        continue

                    mtype = msg.get("type")
                    if mtype == "ping":
                        await _send_json(websocket, {"type": "pong"})
                    elif mtype == "audio_chunk":
                        pcm_b64 = msg.get("pcm_b64") or ""
                        if pcm_b64:
                            try:
                                pcm_bytes = base64.b64decode(pcm_b64, validate=True)
                            except (binascii.Error, ValueError, TypeError):
                                await _send_json(websocket, {"type": "error", "code": "INVALID_AUDIO", "message": "Expected base64 PCM audio."})
                                continue
                            await gemini_session.send_realtime_input(
                                audio=types.Blob(data=pcm_bytes, mime_type="audio/pcm;rate=16000")
                            )
                    elif mtype == "audio_stream_end":
                        state["t_end_of_turn"] = time.perf_counter()
                        state["first_audio_logged"] = False
                        await gemini_session.send_realtime_input(audio_stream_end=True)
                    elif mtype == "text_turn":
                        text = str(msg.get("text") or "").strip()
                        if text:
                            state["latest_user_transcript"] = text
                            state["drop_provider_playback"] = False
                            state["grounded_playback"] = False
                            state["fallback_prompt"] = ""
                            state["t_end_of_turn"] = time.perf_counter()
                            state["first_audio_logged"] = False
                            await _send_json(
                                websocket,
                                {"type": "final_transcript", "speaker": "caller", "text": text},
                            )
                            await gemini_session.send_realtime_input(text=text)
                    elif mtype == "barge_in":
                        dialogue.clear()
                        state["latest_user_transcript"] = ""
                        state["fallback_prompt"] = ""
                        state["drop_provider_playback"] = True
                        state["armed_voice_offer"] = state["voice_offer_candidate"] = None
                        await _handle_barge_in(
                            websocket,
                            service,
                            actor,
                            session_id,
                            str(msg.get("reason") or "caller_interrupted"),
                        )
                    elif mtype == "confirm_explicit":
                        await _handle_explicit_confirm(
                            websocket, service, actor, session_id, msg, simulated=False
                        )
            except WebSocketDisconnect:
                stop_event.set()

        async def _prepare_observed_request() -> dict[str, Any]:
            utterance = state["latest_user_transcript"].strip()
            state["latest_user_transcript"] = ""
            if not utterance:
                return {"ok": False, "code": "MISSING_REQUEST_INTENT", "message": "Wait for an observed caller transcript."}
            request = dialogue.request(session_id, utterance)
            try:
                prep = await anyio.to_thread.run_sync(
                    service.prepare_hold, actor, request,
                )
                dialogue.focus_order(prep.order.order_id)
                spoken_id = "R M C " + " ".join(prep.order.order_id.removeprefix("RMC-"))
                state["fallback_prompt"] = f"Order {spoken_id}, load {prep.load.load_seq}. Your response is next."
                payload = prep.model_dump()
                state["voice_offer_candidate"] = (prep.proposal.proposal_id, utterance.casefold())
                await _send_json(websocket, {"type": "proposal_ready", **payload})
                return payload
            except PourHoldError as exc:
                intent = evaluate_hold_request(utterance)
                if exc.code == "AMBIGUOUS_ORDER" and exc.payload.get("candidates") and intent.target_load_seq:
                    dialogue.ask_order(intent.target_load_seq)
                    state["fallback_prompt"] = f"Which order is load {intent.target_load_seq} for?"
                elif exc.code in {"AMBIGUOUS_LOAD", "LOAD_IN_TRANSIT", "BATCHING_STARTED", "LOAD_ALREADY_HELD"} and request.order_id:
                    try:
                        detail = await anyio.to_thread.run_sync(service.get_order_detail, actor, request.order_id)
                    except PourHoldError:
                        dialogue.clear()
                    else:
                        alternative = exc.code != "AMBIGUOUS_LOAD" and any(
                            load.status == "QUEUED" and not load.batch_started_at for load in detail.order.loads
                        )
                        dialogue.focus_order(request.order_id, needs_load=exc.code == "AMBIGUOUS_LOAD" or alternative)
                        if exc.code == "AMBIGUOUS_LOAD":
                            state["fallback_prompt"] = "Which load number on this order?"
                        if alternative:
                            exc.payload["spoken_message"] = (
                                f"{exc.spoken_message} You can say another load number for {request.order_id}."
                            )
                elif exc.code in {"HOLD_NEGATED", "ORDER_NOT_FOUND", "FORBIDDEN_SCOPE", "ORDER_MISMATCH", "AMBIGUOUS_ORDER"}:
                    dialogue.clear()
                if not state["fallback_prompt"]:
                    state["fallback_prompt"] = "Check the dispatch response before continuing."
                await _send_json(websocket, {"type": "clarification_or_refusal", **exc.payload})
                return exc.payload

        async def _report_order_status(utterance: str) -> dict[str, Any]:
            answer = order_clarification_answer(utterance)
            order_id = spoken_order_id(utterance) or answer
            if order_id:
                try:
                    detail = await anyio.to_thread.run_sync(service.get_order_detail, actor, order_id)
                except PourHoldError as exc:
                    dialogue.clear()
                    await _send_json(websocket, {"type": "clarification_or_refusal", **exc.payload})
                    return exc.payload
                if answer:
                    dialogue.focus_order(order_id)
                message = _order_status_message(detail.order, utterance)
                payload = {"ok": True, "order": detail.order.model_dump(), "spoken_message": message}
            else:
                listed = await anyio.to_thread.run_sync(service.list_orders, actor)
                ids = ", ".join(order.order_id for order in listed.orders)
                message = (f"Orders at your site: {ids}. Which order and load do you need?"
                           if ids else "No active orders are available at your site.")
                payload = {"ok": True, "orders": [o.model_dump() for o in listed.orders], "spoken_message": message}
            event = {"type": "assistant_transcript", "text": message}
            if order_id:
                event["order"] = payload["order"]
            await _send_json(websocket, event)
            return payload

        async def _commit_observed_confirmation(args: dict[str, Any], observed_transcript: str) -> dict[str, Any]:
            t0 = time.perf_counter()
            # Security boundary: ONLY trust server-observed user speech transcription;
            # NEVER fall back to model-supplied confirmation_transcript or explicit_confirm=True.
            try:
                req = ConfirmHoldRequest.model_validate({
                    "session_id": session_id,
                    "proposal_id": args.get("proposal_id"),
                    "revision": args.get("revision"),
                    "operation_id": args.get("operation_id"),
                    "transcript": observed_transcript,
                }, strict=True)
                if observed_transcript:
                    proposal = await anyio.to_thread.run_sync(service.store.get_proposal, req.proposal_id)
                    if proposal and proposal.session_id == session_id and proposal.operation_id == req.operation_id:
                        await _send_json(websocket, {
                            "type": "hold_confirmation_pending",
                            "operation_id": req.operation_id,
                            "session_id": session_id,
                            "order_id": proposal.order_id,
                            "proposal_id": proposal.proposal_id,
                        })
                res = await anyio.to_thread.run_sync(
                    service.confirm_hold,
                    actor,
                    req,
                )
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                payload = res.model_dump()
                await _send_json(
                    websocket,
                    {
                        "type": "hold_outcome",
                        **payload,
                        "timing": {"confirm_to_commit_ms": elapsed_ms, "simulated": False},
                    },
                )
                await _send_json(
                    websocket,
                    {
                        "type": "latency_metric",
                        "e2e_first_audio_ms": None,
                        "confirm_to_commit_ms": elapsed_ms,
                        "simulated": False,
                    },
                )
                return payload
            except PourHoldError as exc:
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                ev_type = (
                    "hold_outcome"
                    if exc.code in ("BATCHING_STARTED", "STALE_PROPOSAL", "VERSION_CONFLICT", "INVALID_LOAD_STATUS")
                    else "clarification_or_refusal"
                )
                await _send_json(
                    websocket,
                    {
                        "type": ev_type,
                        **exc.payload,
                        "timing": {"confirm_to_commit_ms": elapsed_ms, "simulated": False},
                    },
                )
                return exc.payload

        async def _pending_voice_confirmation(utterance: str) -> ActionProposalRecord | None:
            armed = state["armed_voice_offer"]
            if not utterance or not armed:
                return None
            offer_id, request_text = armed
            if utterance.casefold() == request_text:
                return None
            session = await anyio.to_thread.run_sync(service.store.get_session, session_id)
            if not session or session.active_proposal_id != offer_id:
                return None
            proposal = await anyio.to_thread.run_sync(service.store.get_proposal, session.active_proposal_id)
            if not proposal or proposal.status != "PENDING_CONFIRM":
                return None
            evaluation = evaluate_confirmation(
                utterance, explicit_confirm=False, target_order_id=proposal.order_id,
                target_load_seq=proposal.load_seq, target_site=session.site_scope,
            )
            return proposal if evaluation.confirmed else None

        async def _execute_tool(fc: Any) -> dict[str, Any]:
            name = fc.name
            args = dict(fc.args or {})
            utterance = state["latest_user_transcript"]
            if settings.gemini_vertex_enabled and not mentions_order_status(utterance):
                if await _pending_voice_confirmation(utterance):
                    # The provider may call the wrong tool or skip tool calling entirely.
                    # Only a completed, fresh transcript can commit the armed offer.
                    return {"ok": False, "code": "VOICE_CONFIRMATION_PENDING", "message": "Wait for the backend to verify the final transcript."}
            if name in {"get_order_status", "prepare_hold", "confirm_hold"} and mentions_order_status(utterance):
                return await _report_order_status(utterance)
            if name in {"get_order_status", "prepare_hold", "confirm_hold"} and dialogue.followup(session_id, utterance):
                return await _prepare_observed_request()
            if name == "get_order_status":
                return await _report_order_status(utterance)

            if name == "prepare_hold":
                return await _prepare_observed_request()

            if name == "confirm_hold":
                if settings.gemini_vertex_enabled:
                    return {"ok": False, "code": "NO_EXACT_CONFIRMATION", "message": "Wait for the caller to confirm the offered load."}
                state["latest_user_transcript"] = ""
                return await _commit_observed_confirmation(args, utterance.strip())

            return {"ok": False, "code": "UNKNOWN_TOOL", "message": f"Unknown tool {name}"}

        async def _apply_spoken_cancellation(utterance: str) -> None:
            # Gemini can acknowledge a cancellation in speech without calling a tool.
            # Resolve it against the active offer so the on-screen confirmation is cleared too.
            intent = evaluate_hold_request(utterance)
            if intent.status == "HOLD_SPECIFIED" or dialogue.followup(session_id, utterance):
                return
            if intent.status == "NEGATED":
                dialogue.clear()
            session = await anyio.to_thread.run_sync(service.store.get_session, session_id)
            if not session or not session.active_proposal_id:
                return
            proposal = await anyio.to_thread.run_sync(service.store.get_proposal, session.active_proposal_id)
            if not proposal or proposal.status != "PENDING_CONFIRM":
                return
            evaluated = evaluate_confirmation(
                utterance, explicit_confirm=False, target_order_id=proposal.order_id,
                target_load_seq=proposal.load_seq, target_site=session.site_scope,
            )
            if evaluated.reason_code != "NEGATED_CONFIRMATION":
                return
            state["latest_user_transcript"] = ""
            try:
                await anyio.to_thread.run_sync(service.confirm_hold, actor, ConfirmHoldRequest(
                    session_id=session_id, proposal_id=proposal.proposal_id,
                    revision=proposal.revision, operation_id=proposal.operation_id, transcript=utterance,
                ))
            except PourHoldError as exc:
                await _send_json(websocket, {"type": "clarification_or_refusal", **exc.payload})

        async def _finish_unresolved_turn() -> None:
            utterance = state["latest_user_transcript"]
            if not utterance:
                return
            if settings.gemini_vertex_enabled and not mentions_order_status(utterance):
                confirmed = await _pending_voice_confirmation(utterance)
                if confirmed:
                    state["armed_voice_offer"] = None
                    result = await _commit_observed_confirmation({
                        "proposal_id": confirmed.proposal_id, "revision": confirmed.revision,
                        "operation_id": confirmed.operation_id,
                    }, utterance)
                    state["fallback_prompt"] = result.get("spoken_message") or result.get("message") or ""
                    return
            session = await anyio.to_thread.run_sync(service.store.get_session, session_id)
            proposal = (await anyio.to_thread.run_sync(service.store.get_proposal, session.active_proposal_id)
                        if session and session.active_proposal_id else None)
            if proposal and proposal.status == "PENDING_CONFIRM" and evaluate_confirmation(
                utterance, explicit_confirm=False, target_order_id=proposal.order_id,
                target_load_seq=proposal.load_seq, target_site=session.site_scope,
            ).confirmed:
                state["fallback_prompt"] = f"Please repeat your response for load {proposal.load_seq}."
                await _send_json(websocket, {
                    "type": "clarification_or_refusal", "code": "VOICE_CONFIRMATION_INCOMPLETE",
                    "message": f"No hold was recorded. Confirm the displayed offer for {proposal.load_id} or repeat the confirmation.",
                })
            elif not state["grounded_playback"] and (order_clarification_answer(utterance) or mentions_order_status(utterance)):
                status = await _report_order_status(utterance)
                if "spoken_message" in status and status.get("ok"):
                    state["fallback_prompt"] = status["spoken_message"].split(" Which load")[0]
            elif not mentions_order_status(utterance) and (mentions_hold_request(utterance) or dialogue.followup(session_id, utterance)):
                # A provider can finish speaking without a tool call. Resolve the request for
                # the caller's screen through the same dispatch rules. Never commit here.
                await _prepare_observed_request()
            elif not state["grounded_playback"]:
                state["fallback_prompt"] = "Which order and load number do you need?"
                await _send_json(websocket, {
                    "type": "clarification_or_refusal", "code": "VOICE_REQUEST_UNRESOLVED",
                    "message": "Say which order and load you want to hold. You can answer one field at a time.",
                })

        async def _gemini_to_ws() -> None:
            # IMPORTANT (google-genai 3.7.0): session.receive() returns when turn_complete is True;
            # loop while running so multi-turn conversations stay alive.
            while not stop_event.is_set():
                async for msg in gemini_session.receive():
                    if stop_event.is_set():
                        break

                    cancelled = msg.tool_call_cancellation
                    if cancelled and cancelled.ids:
                        stale_tool_ids.update(cancelled.ids)
                        state["latest_user_transcript"] = ""
                        state["fallback_prompt"] = ""
                        state["drop_provider_playback"] = True
                        state["armed_voice_offer"] = state["voice_offer_candidate"] = None
                        await _handle_barge_in(
                            websocket,
                            service,
                            actor,
                            session_id,
                            "tool_call_cancelled",
                        )
                        continue

                    sc = msg.server_content
                    if sc:
                        if sc.interrupted:
                            state["latest_user_transcript"] = ""
                            state["fallback_prompt"] = ""
                            state["drop_provider_playback"] = True
                            state["armed_voice_offer"] = state["voice_offer_candidate"] = None
                            await _handle_barge_in(
                                websocket, service, actor, session_id, "gemini_vad_interrupted"
                            )
                            if msg.tool_call:
                                stale_tool_ids.update(fc.id for fc in msg.tool_call.function_calls or [])

                        interim = _safe_text(getattr(sc, "interim_input_transcription", None))
                        if interim:
                            await _send_json(
                                websocket,
                                {"type": "partial_transcript", "speaker": "caller", "text": interim},
                            )

                        transcription = getattr(sc, "input_transcription", None)
                        final_in = _safe_text(transcription)
                        if getattr(transcription, "finished", None) is False:
                            state["latest_user_transcript"] = ""
                            interim, final_in = final_in, ""
                            await _send_json(websocket, {"type": "partial_transcript", "speaker": "caller", "text": interim})
                        if final_in:
                            previous = state["latest_user_transcript"].strip()
                            final_in = final_in.strip()
                            if previous and not final_in.casefold().startswith(previous.casefold()):
                                final_in = previous if previous.casefold().endswith(final_in.casefold()) else f"{previous} {final_in}"
                            state["latest_user_transcript"] = final_in
                            state["drop_provider_playback"] = False
                            state["grounded_playback"] = False
                            state["fallback_prompt"] = ""
                            state["t_end_of_turn"] = time.perf_counter()
                            state["first_audio_logged"] = False
                            await _send_json(
                                websocket,
                                {"type": "final_transcript", "speaker": "caller", "text": final_in},
                            )
                            await _apply_spoken_cancellation(final_in)

                        may_play = state["grounded_playback"] and not state["drop_provider_playback"]
                        if sc.model_turn and sc.model_turn.parts and may_play:
                            for part in sc.model_turn.parts:
                                if part.inline_data and part.inline_data.data:
                                    if state["t_end_of_turn"] and not state["first_audio_logged"]:
                                        state["first_audio_logged"] = True
                                        e2e_ms = round(
                                            (time.perf_counter() - state["t_end_of_turn"]) * 1000.0, 2
                                        )
                                        await _send_json(
                                            websocket,
                                            {
                                                "type": "latency_metric",
                                                "e2e_first_audio_ms": e2e_ms,
                                                "confirm_to_commit_ms": None,
                                                "simulated": False,
                                            },
                                        )
                                    await _send_json(
                                        websocket,
                                        {
                                            "type": "audio_chunk",
                                            "pcm_b64": base64.b64encode(part.inline_data.data).decode("ascii"),
                                            "sample_rate": 24000,
                                        },
                                    )

                    if msg.tool_call and msg.tool_call.function_calls:
                        responses: list[types.FunctionResponse] = []
                        for fc in msg.tool_call.function_calls:
                            if fc.id in stale_tool_ids:
                                continue
                            stale_tool_ids.add(fc.id)
                            observed = bool(state["latest_user_transcript"])
                            try:
                                result = await _execute_tool(fc)
                            except (PourHoldError, ValidationError) as exc:
                                result = exc.payload if isinstance(exc, PourHoldError) else {
                                    "ok": False, "code": "INVALID_TOOL_ARGUMENTS", "message": "Invalid tool arguments."
                                }
                            if observed and fc.name in ("get_order_status", "prepare_hold", "confirm_hold") and result.get("code") != "VOICE_CONFIRMATION_PENDING":
                                state["grounded_playback"] = True
                                if not state["fallback_prompt"]:
                                    state["fallback_prompt"] = result.get("spoken_message") or result.get("message") or ""
                            if settings.gemini_vertex_enabled:
                                result = {
                                    **result,
                                    "status": "ok" if result.get("ok") else str(result.get("code", "refused")).lower(),
                                    "retryable": False,
                                    "message": result.get("spoken_message") or result.get("canonical_readback")
                                    or result.get("message") or "Wait for the caller's next turn.",
                                }
                            responses.append(
                                types.FunctionResponse(
                                    name=fc.name,
                                    id=fc.id,
                                    response=result,
                                )
                            )
                        if responses:
                            await gemini_session.send_tool_response(function_responses=responses)
                    if sc and getattr(sc, "turn_complete", False):
                        await _finish_unresolved_turn()
                        if state["voice_offer_candidate"]:
                            state["armed_voice_offer"] = state["voice_offer_candidate"]
                            state["voice_offer_candidate"] = None
                        prompt = state["fallback_prompt"]
                        if prompt and not state["first_audio_logged"]:
                            await _send_json(websocket, {"type": "assistant_prompt", "text": prompt})
                        state["fallback_prompt"] = ""
                        state["latest_user_transcript"] = ""
                        state["grounded_playback"] = False
                        await _send_json(websocket, {"type": "assistant_turn_complete"})

        ws_task = asyncio.create_task(_ws_to_gemini())
        gemini_task = asyncio.create_task(_gemini_to_ws())
        try:
            done, pending = await asyncio.wait(
                {ws_task, gemini_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            stop_event.set()
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for task in done:
                exc = task.exception()
                if exc is not None and not isinstance(
                    exc, (WebSocketDisconnect, asyncio.CancelledError)
                ):
                    raise exc
        finally:
            stop_event.set()
            for task in (ws_task, gemini_task):
                if not task.done():
                    task.cancel()
            await asyncio.gather(ws_task, gemini_task, return_exceptions=True)


async def voice_websocket_handler(
    websocket: WebSocket,
    service: PourHoldService,
) -> None:
    await websocket.accept()
    auth_res = await _authenticate_ws(websocket, service)
    if auth_res is None:
        return
    actor, requested_session_id = auth_res
    try:
        session_id = await _ensure_caller_session(service, actor, requested_session_id)
    except PourHoldError:
        await websocket.close(code=4403, reason="Session unavailable.")
        return

    sess = await anyio.to_thread.run_sync(service.store.get_session, session_id)
    orders_resp = await anyio.to_thread.run_sync(service.list_orders, actor)

    ready = {
        "type": "session_ready",
        "session": sess.model_dump() if sess else None,
        "voice_mode": service.settings.voice_mode,
        "sample_rate_in": 16000,
        "sample_rate_out": 24000,
        "orders": [o.model_dump() for o in orders_resp.orders],
    }

    try:
        if service.settings.voice_mode == "gemini":
            await _run_gemini_loop(websocket, service, actor, session_id, ready)
        else:
            await _send_json(websocket, ready)
            await _run_simulated_loop(websocket, service, actor, session_id)
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.error("Voice session stopped (%s)", type(exc).__name__)
        try:
            await _send_json(websocket, {"type": "error", "code": "VOICE_UNAVAILABLE", "message": "The voice connection dropped. Check any pending receipt, then reconnect and start the microphone."})
            await websocket.close(code=1011, reason="Reconnect voice and start the microphone again.")
        except (WebSocketDisconnect, RuntimeError):
            pass
    finally:
        # Invalidate any still-unconfirmed offer on disconnect so replayed/reconnected offers fail cleanly
        try:
            await anyio.to_thread.run_sync(
                lambda: service.invalidate_session_proposals(
                    actor,
                    session_id,
                    reason="RECONNECTED",
                    summary="WebSocket disconnected; unconfirmed hold offer invalidated.",
                    mark_session_disconnected=True,
                )
            )
        except Exception:
            pass
