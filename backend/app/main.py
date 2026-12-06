"""FastAPI entrypoint, routes, WebSocket mount, and static SPA serving for PourHold."""

from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated, AsyncIterator

from fastapi import Depends, FastAPI, Query, Request, WebSocket
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles

from backend.app.auth import get_current_actor, get_settings, require_caller, require_dispatcher
from backend.app.config import Settings, load_settings
from backend.app.dispatch_shadow import DispatchShadow, FixtureDispatchFeed, ShadowReviewRequest
from backend.app.dispatcher_assistant import read_order_review, valid_agent_runtime
from backend.app.domain import PourHoldService
from backend.app.firestore_store import FirestoreStore
from backend.app.models import (
    ActorContext,
    CaseStatus,
    CasesListResponse,
    ConfirmHoldRequest,
    ConfirmHoldResponse,
    CreateCallerSessionResponse,
    DemoBatchingRequest,
    DemoDeliveryRequest,
    DemoDeliveryResponse,
    DemoResetRequest,
    DemoTokenRequest,
    DemoTokenResponse,
    DispatcherActionResponse,
    DispatcherReviewSummary,
    HealthResponse,
    LoadRecord,
    OrderDetailResponse,
    OrdersListResponse,
    PourHoldError,
    PrepareHoldRequest,
    PrepareHoldResponse,
    ReceiptDetailResponse,
    ReleaseLoadRequest,
    RemindCaseRequest,
    RemindCaseResponse,
    RescheduleLoadRequest,
    TraceResponse,
)
from backend.app.repository import StoreRepository, utc_now_iso
from backend.app.public_demo import PublicDemo, PublicDemoMiddleware, run_public_voice
from backend.app.sqlite_store import SQLiteStore
from backend.app.voice_bridge import voice_websocket_handler

_DEFAULT_FRONTEND_DIST = Path(__file__).resolve().parents[2] / "frontend" / "dist"


def build_store(settings: Settings) -> StoreRepository:
    if settings.store_mode == "firestore":
        return FirestoreStore(project=settings.google_cloud_project)
    return SQLiteStore(db_path=settings.sqlite_db_path)


def create_app(
    settings: Settings | None = None,
    store: StoreRepository | None = None,
    frontend_dist_dir: Path | None = None,
    dispatch_shadow: DispatchShadow | None = None,
    voice_fixture: bool = False,
) -> FastAPI:
    dist_dir = frontend_dist_dir or _DEFAULT_FRONTEND_DIST

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        cfg = settings or load_settings()
        if cfg.dispatcher_assistant_enabled and not valid_agent_runtime(cfg.agent_engine_resource or ""):
            raise ValueError("AGENT_ENGINE_RESOURCE must be a Google Cloud reasoning engine resource name.")
        demo = PublicDemo(cfg) if cfg.public_demo_enabled else None
        repo = None if demo else store or build_store(cfg)
        if repo is not None:
            repo.initialize()
            if cfg.store_mode == "sqlite" and cfg.demo_simulator_enabled:
                repo.seed_if_empty("standard")
            if cfg.hosted_demo_enabled:
                repo.seed_if_empty("expanded")
        app.state.settings = cfg
        app.state.store = repo
        app.state.service = PourHoldService(store=repo, settings=cfg) if repo is not None else None
        app.state.public_demo = demo
        shadow = dispatch_shadow
        if shadow is None and cfg.dispatch_shadow_fixture:
            shadow = DispatchShadow(
                FixtureDispatchFeed(cfg.dispatch_shadow_fixture),
                cfg.sqlite_db_path.with_suffix(".shadow.sqlite"),
            )
        app.state.dispatch_shadow = shadow
        try:
            yield
        finally:
            if demo is not None:
                demo.close()
            elif store is None and repo is not None:
                repo.close()

    app = FastAPI(
        title="PourHold API",
        version="1.0.0",
        description="Voice-first ReadyMix Concrete load hold & dispatch escalation service.",
        lifespan=lifespan,
    )
    app.add_middleware(PublicDemoMiddleware)

    @app.exception_handler(PourHoldError)
    async def handle_pourhold_error(
        _request: Request, exc: PourHoldError
    ) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content=exc.payload)

    def _service(request: Request) -> PourHoldService:
        workspace = getattr(request.state, "public_workspace", None)
        return workspace.service if workspace is not None else request.app.state.service

    def _cfg(request: Request) -> Settings:
        return get_settings(request)

    # ---------- Health & Auth ----------

    @app.get("/api/health", response_model=HealthResponse)
    def health(request: Request) -> HealthResponse:
        cfg = _cfg(request)
        return HealthResponse(
            status="ok",
            voice_mode=cfg.voice_mode,
            store_mode=cfg.store_mode,
            demo_simulator_enabled=cfg.demo_simulator_enabled and cfg.store_mode == "sqlite",
            hosted_demo_enabled=cfg.hosted_demo_enabled,
            public_demo_enabled=cfg.public_demo_enabled,
            dispatcher_assistant_enabled=cfg.dispatcher_assistant_enabled,
            gemini_configured=cfg.gemini_configured,
            firestore_configured=cfg.firestore_configured,
            enterprise_configured=cfg.enterprise_configured,
            server_time=utc_now_iso(),
            dispatch_shadow_source=request.app.state.dispatch_shadow.feed.source if request.app.state.dispatch_shadow else None,
            voice_fixture=voice_fixture,
        )

    def _shadow(request: Request) -> DispatchShadow:
        shadow = request.app.state.dispatch_shadow
        if shadow is None:
            raise PourHoldError(404, "DISPATCH_SHADOW_DISABLED", "No read-only dispatch feed is configured.")
        return shadow

    @app.get("/api/dispatch-shadow/loads")
    def shadow_loads(request: Request, actor: Annotated[ActorContext, Depends(require_dispatcher)]) -> dict:
        return _shadow(request).loads(actor)

    @app.get("/api/dispatch-shadow/reviews")
    def shadow_reviews(request: Request, actor: Annotated[ActorContext, Depends(require_dispatcher)]) -> list[dict]:
        return _shadow(request).reviews(actor)

    @app.post("/api/dispatch-shadow/reviews")
    def submit_shadow_review(
        request: Request, body: ShadowReviewRequest, actor: Annotated[ActorContext, Depends(require_dispatcher)]
    ) -> dict:
        return _shadow(request).submit(actor, body)

    @app.post("/api/dispatch-shadow/reviews/{operation_id}/reconcile")
    def reconcile_shadow_review(
        request: Request, operation_id: str, actor: Annotated[ActorContext, Depends(require_dispatcher)]
    ) -> dict:
        return _shadow(request).reconcile(actor, operation_id)

    @app.get("/api/auth/me", response_model=ActorContext)
    def auth_me(
        actor: Annotated[ActorContext, Depends(get_current_actor)],
    ) -> ActorContext:
        return actor

    @app.post("/api/auth/demo-token", response_model=DemoTokenResponse)
    def issue_demo_token(
        request: Request, body: DemoTokenRequest
    ) -> DemoTokenResponse:
        cfg = _cfg(request)
        if not cfg.demo_simulator_enabled or cfg.store_mode != "sqlite":
            raise PourHoldError(
                403,
                "DEMO_SIMULATOR_DISABLED",
                "Demo login selector is disabled when DEMO_SIMULATOR_ENABLED=false.",
            )
        if body.persona == "caller_tower_b":
            return DemoTokenResponse(
                token=cfg.caller_token,
                actor_id="caller_tower_b",
                role="caller",
                org_id="demo-rmc",
                site_scope="Tower B",
                plant_scope=None,
            )
        return DemoTokenResponse(
            token=cfg.dispatcher_token,
            actor_id="dispatcher_plant_01",
            role="dispatcher",
            org_id="demo-rmc",
            site_scope=None,
            plant_scope="PLANT-01",
        )

    # ---------- Scoped Read Endpoints ----------

    @app.get("/api/orders", response_model=OrdersListResponse)
    def list_orders(
        request: Request,
        actor: Annotated[ActorContext, Depends(get_current_actor)],
    ) -> OrdersListResponse:
        return _service(request).list_orders(actor)

    @app.get("/api/orders/{order_id}", response_model=OrderDetailResponse)
    def get_order(
        request: Request,
        order_id: str,
        actor: Annotated[ActorContext, Depends(get_current_actor)],
    ) -> OrderDetailResponse:
        return _service(request).get_order_detail(actor, order_id)

    @app.get("/api/cases", response_model=CasesListResponse)
    def list_cases(
        request: Request,
        actor: Annotated[ActorContext, Depends(get_current_actor)],
        status: CaseStatus | None = Query(default=None),
        order_id: str | None = Query(default=None),
    ) -> CasesListResponse:
        return _service(request).list_cases(actor, status=status, order_id=order_id)

    @app.get("/api/traces/{order_id}", response_model=TraceResponse)
    def get_trace(
        request: Request,
        order_id: str,
        actor: Annotated[ActorContext, Depends(get_current_actor)],
    ) -> TraceResponse:
        return _service(request).get_trace(actor, order_id)

    @app.post("/api/traces/{order_id}/review-summary", response_model=DispatcherReviewSummary)
    def review_summary(
        request: Request,
        order_id: str,
        actor: Annotated[ActorContext, Depends(require_dispatcher)],
    ) -> DispatcherReviewSummary:
        cfg = _cfg(request)
        if not cfg.dispatcher_assistant_enabled or not cfg.agent_engine_resource:
            raise PourHoldError(404, "ASSISTANT_DISABLED", "The dispatch assistant is disabled.")
        # This runtime uses the dedicated read credential for the fictional demo plant.
        if actor.org_id != "demo-rmc" or actor.plant_scope != "PLANT-01":
            raise PourHoldError(403, "FORBIDDEN_SCOPE", "This dispatch assistant is limited to the demo plant.")
        order = _service(request).get_order_detail(actor, order_id).order
        return DispatcherReviewSummary(
            order_id=order.order_id,
            summary=read_order_review(cfg.agent_engine_resource, order_id=order.order_id, actor_id=actor.actor_id),
        )

    @app.get("/api/receipts/{operation_id}", response_model=ReceiptDetailResponse)
    def get_receipt(
        request: Request,
        operation_id: str,
        actor: Annotated[ActorContext, Depends(get_current_actor)],
    ) -> ReceiptDetailResponse:
        return _service(request).get_receipt_detail(actor, operation_id)

    # ---------- Caller Session & Two-Step Hold Endpoints ----------

    @app.post("/api/caller/sessions", response_model=CreateCallerSessionResponse)
    def create_caller_session(
        request: Request,
        actor: Annotated[ActorContext, Depends(require_caller)],
    ) -> CreateCallerSessionResponse:
        return _service(request).create_caller_session(actor)

    @app.post("/api/caller/sessions/{session_id}/invalidate")
    def invalidate_session(
        request: Request,
        session_id: str,
        actor: Annotated[ActorContext, Depends(require_caller)],
        reason: str = "RECONNECTED",
    ) -> dict[str, object]:
        sess = _service(request).invalidate_session_proposals(
            actor,
            session_id,
            reason=reason,
            summary=f"Session proposals invalidated ({reason}).",
        )
        return {"ok": True, "session": sess}

    @app.post("/api/voice/prepare-hold", response_model=PrepareHoldResponse)
    def prepare_hold(
        request: Request,
        body: PrepareHoldRequest,
        actor: Annotated[ActorContext, Depends(require_caller)],
    ) -> PrepareHoldResponse:
        return _service(request).prepare_hold(actor, body)

    @app.post("/api/voice/confirm-hold", response_model=ConfirmHoldResponse)
    def confirm_hold(
        request: Request,
        body: ConfirmHoldRequest,
        actor: Annotated[ActorContext, Depends(require_caller)],
    ) -> ConfirmHoldResponse:
        return _service(request).confirm_hold(actor, body)

    # ---------- Dispatcher Endpoints ----------

    @app.post(
        "/api/dispatcher/loads/{load_id}/release",
        response_model=DispatcherActionResponse,
    )
    def dispatcher_release(
        request: Request,
        load_id: str,
        body: ReleaseLoadRequest,
        actor: Annotated[ActorContext, Depends(require_dispatcher)],
    ) -> DispatcherActionResponse:
        return _service(request).dispatcher_release(actor, load_id, body)

    @app.post(
        "/api/dispatcher/loads/{load_id}/reschedule",
        response_model=DispatcherActionResponse,
    )
    def dispatcher_reschedule(
        request: Request,
        load_id: str,
        body: RescheduleLoadRequest,
        actor: Annotated[ActorContext, Depends(require_dispatcher)],
    ) -> DispatcherActionResponse:
        return _service(request).dispatcher_reschedule(actor, load_id, body)

    @app.post(
        "/api/dispatcher/cases/{case_id}/remind",
        response_model=RemindCaseResponse,
    )
    def dispatcher_remind_case(
        request: Request,
        case_id: str,
        actor: Annotated[ActorContext, Depends(require_dispatcher)],
        body: RemindCaseRequest | None = None,
    ) -> RemindCaseResponse:
        return _service(request).dispatcher_remind_case(
            actor, case_id, body or RemindCaseRequest()
        )

    # ---------- Demo Simulator Endpoints ----------

    @app.post("/api/demo/loads/{load_id}/batching", response_model=LoadRecord)
    def demo_advance_batching(
        request: Request,
        load_id: str,
        actor: Annotated[ActorContext, Depends(require_dispatcher)],
        body: DemoBatchingRequest | None = None,
    ) -> LoadRecord:
        return _service(request).demo_advance_batching(
            actor, load_id, body or DemoBatchingRequest()
        )

    @app.post("/api/demo/reset", response_model=OrdersListResponse)
    def demo_reset(
        request: Request,
        actor: Annotated[ActorContext, Depends(require_dispatcher)],
        body: DemoResetRequest | None = None,
    ) -> OrdersListResponse:
        return _service(request).demo_reset(actor, body or DemoResetRequest())

    @app.post("/api/demo/loads/{load_id}/delivery-events", response_model=DemoDeliveryResponse)
    def demo_delivery_event(
        request: Request,
        load_id: str,
        actor: Annotated[ActorContext, Depends(require_dispatcher)],
        body: DemoDeliveryRequest,
    ) -> DemoDeliveryResponse:
        return _service(request).demo_delivery_event(actor, load_id, body)

    # ---------- WebSocket Voice Bridge ----------

    @app.websocket("/ws/voice")
    async def ws_voice(websocket: WebSocket) -> None:
        workspace = getattr(websocket.state, "public_workspace", None)
        if workspace is not None:
            await run_public_voice(voice_websocket_handler, websocket, workspace)
            return
        service = websocket.app.state.service
        await voice_websocket_handler(websocket, service)

    # ---------- Static Frontend Serving (when built) ----------

    assets_dir = dist_dir / "assets"
    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="frontend-assets")

    @app.get("/", include_in_schema=False)
    def serve_spa_root() -> object:
        index_file = dist_dir / "index.html"
        if index_file.is_file():
            return FileResponse(str(index_file))
        return JSONResponse(
            status_code=200,
            content={
                "service": "PourHold API",
                "frontend_built": False,
                "message": "Frontend build not found at frontend/dist. Run npm run build in frontend/.",
            },
        )

    @app.get("/{full_path:path}", include_in_schema=False)
    def serve_spa_fallback(full_path: str) -> object:
        if full_path.startswith(("api/", "ws/")):
            return JSONResponse(
                status_code=404,
                content={"ok": False, "code": "NOT_FOUND", "message": "Endpoint not found."},
            )
        candidate = (dist_dir / full_path).resolve()
        dist_resolved = dist_dir.resolve()
        if (
            dist_dir.is_dir()
            and candidate.is_file()
            and candidate.is_relative_to(dist_resolved)
        ):
            return FileResponse(str(candidate))
        index_file = dist_dir / "index.html"
        if index_file.is_file():
            return FileResponse(str(index_file))
        return JSONResponse(
            status_code=404,
            content={"ok": False, "code": "NOT_FOUND", "message": "Resource not found."},
        )

    return app


app = create_app()
