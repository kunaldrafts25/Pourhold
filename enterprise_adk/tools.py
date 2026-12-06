"""Read-only Google ADK tools for PourHold Dispatcher Assistant.

All tools authenticate strictly via ``ENTERPRISE_SERVICE_TOKEN`` (mapped on the
backend to the read-only ``enterprise_agent`` actor) and issue only HTTP GET
requests against PourHold's read endpoints. Direct hold/release/reschedule
mutations are never exposed to the model.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

import httpx

_PLACEHOLDER_PREFIXES = (
    "replace_with_",
    "your_",
    "todo",
    "changeme",
    "example_",
)

_custom_client_factory: Callable[[], httpx.Client] | None = None


def configure_client_factory(factory: Callable[[], httpx.Client] | None) -> None:
    """Override httpx.Client creation (for in-process ASGI tests)."""
    global _custom_client_factory
    _custom_client_factory = factory


def _is_placeholder(value: str | None) -> bool:
    if value is None:
        return True
    cleaned = value.strip()
    if not cleaned:
        return True
    lower = cleaned.lower()
    if lower.startswith("<") and lower.endswith(">"):
        return True
    return any(lower.startswith(prefix) for prefix in _PLACEHOLDER_PREFIXES)


def _get_api_base_url() -> str:
    return (os.getenv("POURHOLD_API_BASE_URL") or "http://127.0.0.1:8000").strip().rstrip("/")


def _get_dispatcher_ui_url() -> str:
    raw = os.getenv("POURHOLD_DISPATCHER_UI_URL")
    if raw and raw.strip():
        return raw.strip().rstrip("/")
    return _get_api_base_url()


def _get_service_token() -> str | None:
    token = os.getenv("ENTERPRISE_SERVICE_TOKEN")
    if _is_placeholder(token):
        return None
    return token.strip()  # type: ignore[union-attr]


def _get_timeout_seconds() -> float:
    raw = (os.getenv("POURHOLD_HTTP_TIMEOUT_SECONDS") or "10.0").strip()
    try:
        val = float(raw)
        return val if val > 0 else 10.0
    except ValueError:
        return 10.0


def build_dispatcher_review_url(
    order_id: str | None = None,
    case_id: str | None = None,
    load_id: str | None = None,
) -> str:
    """Return a deep link to the authenticated Dispatcher Review UI."""
    params: dict[str, str] = {"view": "dispatcher"}
    if order_id:
        params["order_id"] = order_id
    if case_id:
        params["case_id"] = case_id
    if load_id:
        params["load_id"] = load_id
    return f"{_get_dispatcher_ui_url()}/?{urlencode(params)}"


def _api_get(
    path: str, *, params: dict[str, Any] | None = None
) -> tuple[bool, int, dict[str, Any]]:
    """Execute an authenticated read-only HTTP GET against PourHold."""
    token = _get_service_token()
    if not token:
        return (
            False,
            0,
            {
                "ok": False,
                "code": "MISSING_ENTERPRISE_SERVICE_TOKEN",
                "message": (
                    "ENTERPRISE_SERVICE_TOKEN is missing or still a placeholder. "
                    "Set it to the backend's read-only enterprise service token."
                ),
            },
        )

    clean_params = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
    headers = {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json",
    }

    try:
        if _custom_client_factory is not None:
            client_ctx = _custom_client_factory()
        else:
            client_ctx = httpx.Client(
                base_url=_get_api_base_url(),
                timeout=_get_timeout_seconds(),
            )
        with client_ctx as client:
            response = client.get(path, headers=headers, params=clean_params or None)
    except httpx.RequestError as exc:
        return (
            False,
            0,
            {
                "ok": False,
                "code": "BACKEND_UNREACHABLE",
                "message": f"Unable to reach PourHold backend at {_get_api_base_url()}: {exc}",
            },
        )

    try:
        data = response.json()
    except ValueError:
        data = {"message": response.text}

    if not isinstance(data, dict):
        data = {"data": data}

    if response.status_code >= 400:
        return (
            False,
            response.status_code,
            {
                "ok": False,
                "status_code": response.status_code,
                "code": data.get("code") or data.get("reason_code") or "HTTP_ERROR",
                "reason_code": data.get("reason_code") or data.get("code"),
                "message": data.get("message") or data.get("detail") or f"HTTP {response.status_code}",
            },
        )

    return True, response.status_code, data


def _required_reviewer(
    plant_id: str | None,
    status: str | None,
    resolved_by: str | None = None,
) -> str:
    plant = plant_id or "PLANT-01"
    if status in ("OPEN", "OVERDUE"):
        return f"Plant Dispatcher ({plant}) — action required in Dispatcher Queue"
    if status == "RESOLVED":
        return f"Resolved by {resolved_by or f'Plant Dispatcher ({plant})'}"
    return f"Plant Dispatcher ({plant})"


def _summarize_receipt(receipt: dict[str, Any]) -> dict[str, Any]:
    return {
        "operation_id": receipt.get("operation_id"),
        "receipt_code": receipt.get("receipt_code"),
        "order_id": receipt.get("order_id"),
        "load_id": receipt.get("load_id"),
        "action_type": receipt.get("action_type"),
        "outcome": receipt.get("outcome"),
        "reason_code": receipt.get("reason_code"),
        "sub_reason": receipt.get("sub_reason"),
        "message": receipt.get("message"),
        "before_status": receipt.get("before_status"),
        "after_status": receipt.get("after_status"),
        "load_version_before": receipt.get("load_version_before"),
        "load_version_after": receipt.get("load_version_after"),
        "case_id": receipt.get("case_id"),
        "created_at": receipt.get("created_at"),
    }


def _summarize_case(
    case: dict[str, Any],
    *,
    receipt: dict[str, Any] | None = None,
    load: dict[str, Any] | None = None,
) -> dict[str, Any]:
    order_id = case.get("order_id")
    case_id = case.get("case_id")
    load_id = case.get("load_id")
    plant_id = case.get("plant_id")
    status = case.get("status")
    resolved_by = case.get("resolved_by")

    summary: dict[str, Any] = {
        "case_id": case_id,
        "case_type": case.get("case_type"),
        "status": status,
        "priority": case.get("priority"),
        "plant_id": plant_id,
        "order_id": order_id,
        "load_id": load_id,
        "reason_code": case.get("reason_code"),
        "summary": case.get("summary"),
        "operation_id": case.get("operation_id"),
        "receipt_code": case.get("receipt_code"),
        "reminder_count": case.get("reminder_count", 0),
        "last_reminded_at": case.get("last_reminded_at"),
        "overdue_at": case.get("overdue_at"),
        "resolved_at": case.get("resolved_at"),
        "resolved_by": resolved_by,
        "resolution_note": case.get("resolution_note"),
        "created_at": case.get("created_at"),
        "updated_at": case.get("updated_at"),
        "required_reviewer": _required_reviewer(plant_id, status, resolved_by),
        "dispatcher_review_url": build_dispatcher_review_url(
            order_id=order_id, case_id=case_id, load_id=load_id
        ),
    }
    if receipt:
        summary["receipt"] = _summarize_receipt(receipt)
    if load:
        summary["load_status"] = load.get("status")
        summary["load_version"] = load.get("version")
        summary["batch_started_at"] = load.get("batch_started_at")
        summary["held_at"] = load.get("held_at")
        summary["load"] = {
            "load_id": load.get("load_id"),
            "load_seq": load.get("load_seq"),
            "status": load.get("status"),
            "version": load.get("version"),
            "batch_started_at": load.get("batch_started_at"),
            "held_at": load.get("held_at"),
            "held_by": load.get("held_by"),
            "scheduled_window": load.get("scheduled_window"),
            "updated_at": load.get("updated_at"),
        }
    return summary


def _build_timestamped_facts(
    *,
    order: dict[str, Any] | None = None,
    proposals: list[dict[str, Any]] | None = None,
    receipts: list[dict[str, Any]] | None = None,
    cases: list[dict[str, Any]] | None = None,
    audit_events: list[dict[str, Any]] | None = None,
) -> list[str]:
    facts: list[str] = []
    if order:
        for load in order.get("loads", []):
            parts = [
                f"{load.get('load_id')} (seq {load.get('load_seq')}, {load.get('volume_m3')} m3 {load.get('mix_grade')}): "
                f"status={load.get('status')}, version={load.get('version')}"
            ]
            if load.get("batch_started_at"):
                parts.append(f"batch_started_at={load.get('batch_started_at')}")
            if load.get("held_at"):
                parts.append(f"held_at={load.get('held_at')}")
            if load.get("scheduled_window"):
                parts.append(f"window={load.get('scheduled_window')}")
            parts.append(f"updated_at={load.get('updated_at')}")
            facts.append(f"[{load.get('updated_at')}] Load state: " + ", ".join(parts))

    for prop in proposals or []:
        correction_note = ""
        if prop.get("correction_detected") and prop.get("superseded_phrase"):
            correction_note = f"; superseded '{prop.get('superseded_phrase')}'"
        inval = f"; invalidation_reason={prop.get('invalidation_reason')}" if prop.get("invalidation_reason") else ""
        facts.append(
            f"[{prop.get('created_at')}] Proposal {prop.get('proposal_id')} (rev {prop.get('revision')}) "
            f"for {prop.get('load_id')}: status={prop.get('status')}{correction_note}{inval}; "
            f"readback='{prop.get('canonical_readback')}'"
        )

    for rec in receipts or []:
        facts.append(
            f"[{rec.get('created_at')}] Receipt {rec.get('receipt_code')} (operation_id={rec.get('operation_id')}) "
            f"for {rec.get('load_id')}: outcome={rec.get('outcome')}, reason={rec.get('reason_code')}"
            + (f" ({rec.get('sub_reason')})" if rec.get("sub_reason") else "")
            + f", transition={rec.get('before_status')}->{rec.get('after_status')} "
            + f"(v{rec.get('load_version_before')}->v{rec.get('load_version_after')}): {rec.get('message')}"
        )

    for case in cases or []:
        reviewer = _required_reviewer(case.get("plant_id"), case.get("status"), case.get("resolved_by"))
        overdue = f", overdue_at={case.get('overdue_at')}" if case.get("overdue_at") else ""
        facts.append(
            f"[{case.get('created_at')}] Case {case.get('case_id')} ({case.get('case_type')}, "
            f"priority={case.get('priority')}, status={case.get('status')}{overdue}): "
            f"reason={case.get('reason_code')}, receipt={case.get('receipt_code')}, reviewer={reviewer}"
        )

    for ev in audit_events or []:
        facts.append(
            f"[{ev.get('created_at')}] Audit #{ev.get('seq')} {ev.get('event_type')} "
            f"by {ev.get('actor_id')} ({ev.get('actor_role')}): {ev.get('summary')}"
        )

    return facts


def find_order(
    query: str = "",
    site_name: str = "",
    plant_id: str = "",
) -> dict[str, Any]:
    """Search scoped PourHold concrete orders and loads.

    Args:
        query: Optional search string matching order ID (e.g. 'RMC-417'), load ID
            (e.g. 'RMC-417-L2'), site name (e.g. 'Tower B'), customer name, or mix grade.
        site_name: Optional site name filter (case-insensitive substring).
        plant_id: Optional plant ID filter (e.g. 'PLANT-01').

    Returns:
        Dictionary containing matched orders with load statuses, open cases,
        matching receipt IDs, UTC timestamps, and dispatcher review URLs.
    """
    ok, _status, payload = _api_get("/api/orders")
    if not ok:
        return {**payload, "dispatcher_review_url": build_dispatcher_review_url()}

    orders = payload.get("orders", [])
    q_norm = query.strip().lower()
    site_norm = site_name.strip().lower()
    plant_norm = plant_id.strip().lower()

    matched: list[dict[str, Any]] = []
    for order in orders:
        if plant_norm and plant_norm not in str(order.get("plant_id", "")).lower():
            continue
        if site_norm and site_norm not in str(order.get("site_name", "")).lower():
            continue
        if q_norm:
            haystack_parts = [
                str(order.get("order_id", "")),
                str(order.get("site_name", "")),
                str(order.get("site_code", "")),
                str(order.get("customer_name", "")),
                str(order.get("mix_grade", "")),
                str(order.get("plant_id", "")),
            ]
            haystack_parts.extend(str(ld.get("load_id", "")) for ld in order.get("loads", []))
            if not any(q_norm in part.lower() for part in haystack_parts):
                continue
        matched.append(order)

    enriched_orders: list[dict[str, Any]] = []
    for order in matched[:5]:
        oid = str(order.get("order_id"))
        ok_trace, _st, trace_payload = _api_get(f"/api/traces/{oid}")
        cases = trace_payload.get("cases", []) if ok_trace else []
        receipts = trace_payload.get("receipts", []) if ok_trace else []
        open_cases = [
            _summarize_case(c) for c in cases if c.get("status") in ("OPEN", "OVERDUE")
        ]
        enriched_orders.append(
            {
                **order,
                "open_cases": open_cases,
                "receipt_ids": [
                    {
                        "operation_id": r.get("operation_id"),
                        "receipt_code": r.get("receipt_code"),
                        "load_id": r.get("load_id"),
                        "outcome": r.get("outcome"),
                        "reason_code": r.get("reason_code"),
                        "created_at": r.get("created_at"),
                    }
                    for r in receipts
                ],
                "dispatcher_review_url": build_dispatcher_review_url(order_id=oid),
            }
        )

    primary_order_id = enriched_orders[0]["order_id"] if len(enriched_orders) == 1 else None
    return {
        "ok": True,
        "matched_count": len(enriched_orders),
        "total_scoped_orders": len(orders),
        "orders": enriched_orders,
        "available_order_ids": [o.get("order_id") for o in orders],
        "server_time": payload.get("server_time"),
        "dispatcher_review_url": build_dispatcher_review_url(order_id=primary_order_id),
    }


def get_dispatch_case(
    case_id: str = "",
    order_id: str = "",
    receipt_id: str = "",
) -> dict[str, Any]:
    """Fetch a dispatch review or exception case, receipt proof, and load state.

    Provide at least one of ``case_id``, ``order_id``, or ``receipt_id`` (which
    accepts either an ``operation_id`` such as ``op_...`` or a human-readable
    ``receipt_code`` such as ``PH-417-02-ESC01``).

    Args:
        case_id: Review case identifier (e.g. 'case_...').
        order_id: Concrete order identifier (e.g. 'RMC-417').
        receipt_id: Operation ID or receipt code (e.g. 'PH-417-02-ESC01').

    Returns:
        Grounded case details, matching receipt IDs, UTC timestamped facts,
        required dispatcher reviewer, and a link to the dispatcher review screen.
    """
    cid = case_id.strip()
    oid = order_id.strip()
    rid = receipt_id.strip()

    if not (cid or oid or rid):
        return {
            "ok": False,
            "code": "MISSING_IDENTIFIER",
            "message": "Provide at least one of case_id, order_id, or receipt_id.",
            "dispatcher_review_url": build_dispatcher_review_url(),
        }

    if rid:
        ok_rec, _st, rec_payload = _api_get(f"/api/receipts/{rid}")
        if not ok_rec:
            return {
                **rec_payload,
                "dispatcher_review_url": build_dispatcher_review_url(order_id=oid or None),
            }
        receipt = rec_payload.get("receipt", {})
        order = rec_payload.get("order", {})
        load = rec_payload.get("load", {})
        case = rec_payload.get("case")
        resolved_oid = str(order.get("order_id") or receipt.get("order_id") or "")
        summarized_case = _summarize_case(case, receipt=receipt, load=load) if case else None
        facts = _build_timestamped_facts(
            order=order,
            receipts=[receipt] if receipt else [],
            cases=[case] if case else [],
        )
        return {
            "ok": True,
            "lookup_by": "receipt_id",
            "case": summarized_case,
            "cases": [summarized_case] if summarized_case else [],
            "receipt": _summarize_receipt(receipt),
            "matching_receipt_ids": [_summarize_receipt(receipt)],
            "load": load,
            "order": order,
            "required_reviewer": (
                summarized_case["required_reviewer"]
                if summarized_case
                else _required_reviewer(order.get("plant_id"), None)
            ),
            "timestamped_facts": facts,
            "server_time": rec_payload.get("server_time"),
            "dispatcher_review_url": build_dispatcher_review_url(
                order_id=resolved_oid or None,
                case_id=case.get("case_id") if case else None,
                load_id=load.get("load_id") if load else None,
            ),
        }

    ok_cases, _st, cases_payload = _api_get(
        "/api/cases", params={"order_id": oid} if oid else None
    )
    if not ok_cases:
        return {
            **cases_payload,
            "dispatcher_review_url": build_dispatcher_review_url(order_id=oid or None),
        }

    all_cases: list[dict[str, Any]] = cases_payload.get("cases", [])
    if cid:
        filtered = [c for c in all_cases if str(c.get("case_id", "")).lower() == cid.lower()]
        if not filtered:
            return {
                "ok": False,
                "code": "CASE_NOT_FOUND",
                "message": f"Dispatch review case '{cid}' was not found.",
                "dispatcher_review_url": build_dispatcher_review_url(order_id=oid or None),
            }
        target_cases = filtered
    else:
        target_cases = all_cases

    target_oid = oid or (str(target_cases[0].get("order_id")) if target_cases else "")
    trace_payload: dict[str, Any] = {}
    if target_oid:
        ok_trace, _tst, t_data = _api_get(f"/api/traces/{target_oid}")
        if ok_trace:
            trace_payload = t_data

    order = trace_payload.get("order") or {}
    loads_by_id = {ld.get("load_id"): ld for ld in order.get("loads", [])}
    receipts_list: list[dict[str, Any]] = trace_payload.get("receipts", [])
    receipts_by_op = {r.get("operation_id"): r for r in receipts_list}

    summarized_cases: list[dict[str, Any]] = []
    for case in target_cases:
        op_id = case.get("operation_id")
        matched_receipt = receipts_by_op.get(op_id) if op_id else None
        if matched_receipt is None and op_id:
            ok_r, _rst, r_data = _api_get(f"/api/receipts/{op_id}")
            if ok_r:
                matched_receipt = r_data.get("receipt")
        matched_load = loads_by_id.get(case.get("load_id"))
        summarized_cases.append(
            _summarize_case(case, receipt=matched_receipt, load=matched_load)
        )

    # Prefer active OVERDUE/OPEN case as primary_case, otherwise latest
    ranked = sorted(
        summarized_cases,
        key=lambda c: (
            0 if c.get("status") == "OVERDUE" else (1 if c.get("status") == "OPEN" else 2),
            str(c.get("created_at") or ""),
        ),
    )
    primary_case = ranked[0] if ranked else None
    facts = _build_timestamped_facts(
        order=order or None,
        receipts=receipts_list,
        cases=target_cases,
    )

    return {
        "ok": True,
        "lookup_by": "case_id" if cid else "order_id",
        "case": primary_case,
        "cases": summarized_cases,
        "matching_receipt_ids": [_summarize_receipt(r) for r in receipts_list],
        "order": order or None,
        "required_reviewer": (
            primary_case["required_reviewer"]
            if primary_case
            else _required_reviewer(order.get("plant_id"), None)
        ),
        "timestamped_facts": facts,
        "server_time": trace_payload.get("server_time") or cases_payload.get("server_time"),
        "dispatcher_review_url": build_dispatcher_review_url(
            order_id=target_oid or None,
            case_id=primary_case.get("case_id") if primary_case else None,
            load_id=primary_case.get("load_id") if primary_case else None,
        ),
    }


def get_workflow_trace(order_id: str) -> dict[str, Any]:
    """Return the complete chronological audit trace for a PourHold order.

    Fetches the order's loads, voice proposals (including superseding caller
    corrections), transaction/rejection receipts, dispatch review cases, and
    chronological audit events from ``GET /api/traces/{order_id}``.

    Args:
        order_id: Concrete order ID (e.g. 'RMC-417').

    Returns:
        Full grounded workflow trace with UTC timestamped facts, matching
        receipt IDs, pending dispatcher reviewers, and review screen URL.
    """
    oid = order_id.strip()
    if not oid:
        return {
            "ok": False,
            "code": "MISSING_ORDER_ID",
            "message": "order_id is required (e.g. 'RMC-417').",
            "dispatcher_review_url": build_dispatcher_review_url(),
        }

    ok, _status, payload = _api_get(f"/api/traces/{oid}")
    if not ok:
        return {
            **payload,
            "dispatcher_review_url": build_dispatcher_review_url(order_id=oid),
        }

    order = payload.get("order", {})
    proposals = payload.get("proposals", [])
    receipts = payload.get("receipts", [])
    cases = payload.get("cases", [])
    audit_events = payload.get("audit_events", [])

    loads_by_id = {ld.get("load_id"): ld for ld in order.get("loads", [])}
    receipts_by_op = {r.get("operation_id"): r for r in receipts}
    summarized_cases = [
        _summarize_case(
            c,
            receipt=receipts_by_op.get(c.get("operation_id")),
            load=loads_by_id.get(c.get("load_id")),
        )
        for c in cases
    ]
    pending_reviewers = [
        {
            "case_id": c["case_id"],
            "load_id": c["load_id"],
            "case_type": c["case_type"],
            "status": c["status"],
            "priority": c["priority"],
            "reason_code": c["reason_code"],
            "receipt_code": c.get("receipt_code"),
            "operation_id": c.get("operation_id"),
            "reminder_count": c.get("reminder_count", 0),
            "overdue_at": c.get("overdue_at"),
            "required_reviewer": c["required_reviewer"],
        }
        for c in summarized_cases
        if c.get("status") in ("OPEN", "OVERDUE")
    ]

    primary_case_id = pending_reviewers[0]["case_id"] if pending_reviewers else None
    facts = _build_timestamped_facts(
        order=order,
        proposals=proposals,
        receipts=receipts,
        cases=cases,
        audit_events=audit_events,
    )

    return {
        "ok": True,
        "order": order,
        "proposals": proposals,
        "receipts": [_summarize_receipt(r) for r in receipts],
        "cases": summarized_cases,
        "pending_reviewers": pending_reviewers,
        "audit_events": audit_events,
        "timestamped_facts": facts,
        "server_time": payload.get("server_time"),
        "dispatcher_review_url": build_dispatcher_review_url(
            order_id=oid,
            case_id=primary_case_id,
        ),
    }


def list_pending_exceptions(
    status: str = "",
    order_id: str = "",
) -> dict[str, Any]:
    """List pending dispatch review cases and batching exceptions.

    By default returns all ``OPEN`` and ``OVERDUE`` cases (or filter by
    ``status='OPEN'``, ``'OVERDUE'``, ``'RESOLVED'``, or ``'ALL'``).

    Args:
        status: Optional case status filter ('', 'OPEN', 'OVERDUE', 'RESOLVED', 'ALL').
        order_id: Optional order ID filter (e.g. 'RMC-417').

    Returns:
        Pending exception cases enriched with matching receipt codes, operation IDs,
        load batch/hold timestamps, required reviewers, and dispatcher review URLs.
    """
    status_norm = status.strip().upper()
    oid = order_id.strip()
    api_status = status_norm if status_norm in ("OPEN", "OVERDUE", "RESOLVED") else None

    ok, _code, payload = _api_get(
        "/api/cases",
        params={"status": api_status, "order_id": oid or None},
    )
    if not ok:
        return {
            **payload,
            "dispatcher_review_url": build_dispatcher_review_url(order_id=oid or None),
        }

    cases: list[dict[str, Any]] = payload.get("cases", [])
    if not status_norm:
        cases = [c for c in cases if c.get("status") in ("OPEN", "OVERDUE")]

    receipt_cache: dict[str, dict[str, Any] | None] = {}
    order_cache: dict[str, dict[str, Any]] = {}
    enriched: list[dict[str, Any]] = []

    for case in cases:
        case_oid = str(case.get("order_id") or "")
        op_id = case.get("operation_id")
        receipt_data: dict[str, Any] | None = None
        load_data: dict[str, Any] | None = None

        if op_id:
            if op_id not in receipt_cache:
                ok_r, _rst, r_payload = _api_get(f"/api/receipts/{op_id}")
                receipt_cache[op_id] = r_payload.get("receipt") if ok_r else None
                if ok_r and r_payload.get("order") and case_oid:
                    order_cache.setdefault(case_oid, r_payload["order"])
            receipt_data = receipt_cache[op_id]

        if case_oid and case_oid not in order_cache:
            ok_o, _ost, o_payload = _api_get(f"/api/orders/{case_oid}")
            if ok_o and o_payload.get("order"):
                order_cache[case_oid] = o_payload["order"]

        order_obj = order_cache.get(case_oid)
        if order_obj:
            for ld in order_obj.get("loads", []):
                if ld.get("load_id") == case.get("load_id"):
                    load_data = ld
                    break

        enriched.append(
            _summarize_case(case, receipt=receipt_data, load=load_data)
        )

    return {
        "ok": True,
        "filter": {
            "status": status_norm or "OPEN|OVERDUE",
            "order_id": oid or None,
        },
        "count": len(enriched),
        "exceptions": enriched,
        "server_time": payload.get("server_time"),
        "dispatcher_review_url": build_dispatcher_review_url(order_id=oid or None),
    }
