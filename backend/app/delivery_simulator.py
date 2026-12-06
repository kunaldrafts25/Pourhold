"""Legal transitions and sources for fictional delivery events."""

from typing import NamedTuple

from backend.app.models import DemoDeliveryAction, LoadRecord, LoadStatus, PourHoldError


class DeliveryStep(NamedTuple):
    before: LoadStatus
    after: LoadStatus
    event: str
    source: str
    description: str


DELIVERY_STEPS: dict[DemoDeliveryAction, DeliveryStep] = {
    "ASSIGN_TRUCK": DeliveryStep("QUEUED", "QUEUED", "TRUCK_ASSIGNED", "dispatch", "assigned a truck"),
    "START_BATCH": DeliveryStep("QUEUED", "BATCHING", "BATCHING_STARTED", "batch plant", "started batching"),
    "RECORD_LOADED": DeliveryStep("BATCHING", "LOADED", "LOAD_TICKETED", "batch plant", "recorded loading and issued a ticket"),
    "AUTHORIZE_DISPATCH": DeliveryStep("LOADED", "DISPATCH_AUTHORIZED", "DISPATCH_AUTHORIZED", "dispatch", "authorized dispatch"),
    "RECORD_DEPARTURE": DeliveryStep("DISPATCH_AUTHORIZED", "IN_TRANSIT", "DEPARTURE_OBSERVED", "fleet", "recorded departure"),
    "RECORD_ARRIVAL": DeliveryStep("IN_TRANSIT", "AT_SITE", "ARRIVAL_OBSERVED", "fleet", "recorded site arrival"),
    "START_DISCHARGE": DeliveryStep("AT_SITE", "DISCHARGING", "DISCHARGE_STARTED", "site receiver", "started discharge"),
    "RECORD_DELIVERY": DeliveryStep("DISCHARGING", "DELIVERED", "DELIVERY_RECORDED", "site receiver", "recorded delivery"),
}


def delivery_updates(
    load: LoadRecord,
    action: DemoDeliveryAction,
    *,
    expected_version: int | None,
    expected_updated_at: str | None,
    requested_truck: str | None,
    truck_busy: bool,
    legacy_batch: bool,
    now: str,
) -> tuple[dict, dict]:
    step = DELIVERY_STEPS[action]
    if expected_version is not None and load.version != expected_version:
        raise PourHoldError(409, "VERSION_CONFLICT", f"Version conflict on {load.load_id}: expected v{expected_version}, got v{load.version}.")
    if expected_updated_at is not None and load.updated_at != expected_updated_at:
        raise PourHoldError(409, "STALE_LOAD_SNAPSHOT", "The simulator load was refreshed or reset. Read it again.")
    if load.status != step.before or (step.before == "QUEUED" and load.batch_started_at):
        raise PourHoldError(409, "INVALID_LOAD_STATUS", f"{step.event} requires {step.before}; {load.load_id} is {load.status}.")
    if (action == "ASSIGN_TRUCK") != (requested_truck is not None):
        raise PourHoldError(422, "INVALID_TRUCK_ASSIGNMENT", "Supply a truck only when assigning it.")
    truck_id = load.truck_id
    if requested_truck:
        if truck_id:
            raise PourHoldError(409, "TRUCK_ALREADY_ASSIGNED", f"{load.load_id} already has {truck_id}.")
        if truck_busy:
            raise PourHoldError(409, "TRUCK_BUSY", f"{requested_truck} is assigned to an active load.")
        truck_id = requested_truck
    elif not legacy_batch and not truck_id:
        raise PourHoldError(409, "TRUCK_REQUIRED", "Assign a simulator truck first.")
    batch_started_at = now if action == "START_BATCH" else load.batch_started_at
    ticket = f"SIM-TICKET-{load.load_id}" if action == "RECORD_LOADED" else load.delivery_ticket_id
    if action == "RECORD_LOADED" and not batch_started_at:
        raise PourHoldError(409, "MISSING_BATCH_START", "The simulator has no batch start for this load.")
    if action in {"AUTHORIZE_DISPATCH", "RECORD_DEPARTURE", "RECORD_ARRIVAL", "START_DISCHARGE", "RECORD_DELIVERY"} and not ticket:
        raise PourHoldError(409, "MISSING_DELIVERY_TICKET", "Record loading and issue a simulator ticket first.")

    updates = {
        "status": step.after, "batch_started_at": batch_started_at, "truck_id": truck_id,
        "delivery_ticket_id": ticket, "version": load.version + 1, "updated_at": now,
    }
    details = {
        "source": "simulator", "simulated_authority": step.source, "action": action,
        "batch_started_at": batch_started_at, "truck_id": truck_id, "requested_truck": requested_truck,
        "delivery_ticket_id": ticket, "before_status": load.status, "after_status": step.after,
        "version_before": load.version, "version_after": load.version + 1, "updated_at_before": load.updated_at,
    }
    return updates, details
