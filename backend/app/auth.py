"""Server-side Bearer token authentication and strict scope enforcement."""

from __future__ import annotations

import hmac
from typing import Annotated

from fastapi import Depends, Header, Request

from backend.app.config import Settings
from backend.app.models import ActorContext, OrderRecord, PourHoldError


def resolve_actor_from_token(token: str | None, settings: Settings) -> ActorContext:
    """Map an opaque Bearer token exclusively to a server-defined ActorContext.

    NEVER inspects request body, query params, custom role headers, or model args.
    """
    if not isinstance(token, str) or not token.strip():
        raise PourHoldError(
            401,
            "UNAUTHORIZED",
            "Missing Bearer authorization token.",
        )

    try:
        presented = token.strip().encode("utf-8")
    except UnicodeEncodeError:
        raise PourHoldError(401, "UNAUTHORIZED", "Invalid Bearer authorization token.") from None
    if hmac.compare_digest(presented, settings.caller_token.encode("utf-8")):
        return ActorContext(
            actor_id="caller_tower_b",
            role="caller",
            org_id="demo-rmc",
            site_scope="Tower B",
            plant_scope=None,
        )
    if hmac.compare_digest(presented, settings.dispatcher_token.encode("utf-8")):
        return ActorContext(
            actor_id="dispatcher_plant_01",
            role="dispatcher",
            org_id="demo-rmc",
            site_scope=None,
            plant_scope="PLANT-01",
        )
    if hmac.compare_digest(presented, settings.enterprise_service_token.encode("utf-8")):
        return ActorContext(
            actor_id="enterprise_agent",
            role="enterprise",
            org_id="demo-rmc",
            site_scope=None,
            plant_scope=None,
        )

    raise PourHoldError(
        401,
        "UNAUTHORIZED",
        "Invalid Bearer authorization token.",
    )


def extract_bearer_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    parts = authorization.strip().split(" ", 1)
    if len(parts) != 2 or parts[0].lower() != "bearer":
        return None
    return parts[1].strip()


def get_settings(request: Request) -> Settings:
    workspace = getattr(request.state, "public_workspace", None)
    return workspace.service.settings if workspace is not None else request.app.state.settings


async def get_current_actor(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
) -> ActorContext:
    settings = get_settings(request)
    token = extract_bearer_token(authorization)
    if token is None and authorization:
        raise PourHoldError(
            401,
            "UNAUTHORIZED",
            "Authorization header must use 'Bearer <token>' scheme.",
        )
    return resolve_actor_from_token(token, settings)


def require_caller(
    actor: Annotated[ActorContext, Depends(get_current_actor)],
) -> ActorContext:
    if actor.role != "caller":
        raise PourHoldError(
            403,
            "FORBIDDEN",
            f"Role '{actor.role}' is not authorized for caller voice mutations.",
        )
    return actor


def require_dispatcher(
    actor: Annotated[ActorContext, Depends(get_current_actor)],
) -> ActorContext:
    if actor.role != "dispatcher":
        raise PourHoldError(
            403,
            "FORBIDDEN",
            f"Role '{actor.role}' is not authorized for dispatcher actions.",
        )
    return actor


def check_order_scope(actor: ActorContext, order: OrderRecord) -> None:
    """Enforce tenant, plant, and caller site scope on an order."""
    if order.org_id != actor.org_id:
        raise PourHoldError(
            403,
            "FORBIDDEN_TENANT",
            f"Actor '{actor.actor_id}' cannot access order '{order.order_id}' outside tenant '{actor.org_id}'.",
        )
    if actor.role == "caller" and actor.site_scope:
        if order.site_name.lower() != actor.site_scope.lower():
            raise PourHoldError(
                403,
                "FORBIDDEN_SCOPE",
                f"Caller '{actor.actor_id}' is scoped to '{actor.site_scope}' and cannot access '{order.site_name}'.",
            )
    if actor.role == "dispatcher" and actor.plant_scope:
        if order.plant_id != actor.plant_scope:
            raise PourHoldError(
                403,
                "FORBIDDEN_SCOPE",
                f"Dispatcher '{actor.actor_id}' is scoped to plant '{actor.plant_scope}'.",
            )
