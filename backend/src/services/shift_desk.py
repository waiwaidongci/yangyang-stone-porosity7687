"""Shift-handover library selection and confirmation-ordered desk services."""
from __future__ import annotations

import hashlib
import json
import logging
from uuid import UUID, uuid4

import psycopg.errors

from src.config import settings
from src.database import pool
from src.domain import algorithm, neighbor, rack
from src.domain.contract import Parameters
from src.domain.decision import handoff as handoff_rule
from src.errors import Problem
from src.models import audit, datasets as datasets_model, desk as desk_model, libraries as lib_model

logger = logging.getLogger(__name__)

# Fixed advisory-lock key so all API processes drain the confirmation queue
# one at a time and apply events strictly in confirmation-sequence order.
DESK_ADVISORY_KEY = 88110117


# --------------------------------------------------------------------- helpers

def _library_summary(row):
    if row is None:
        return None
    return {
        "id": str(row["id"]),
        "code": row["code"],
        "name": row["name"],
        "kind": row["kind"],
        "dataset_id": str(row["dataset_id"]) if row.get("dataset_id") else None,
        "meta_alpha": float(row["meta_alpha"]) if row.get("meta_alpha") is not None else 2.0,
        "reference_count": row["reference_count"],
        "holdout_mae": float(row["holdout_mae"]) if row.get("holdout_mae") is not None else None,
        "saturation_misses": row.get("saturation_misses"),
        "capillary_misses": row.get("capillary_misses"),
        "gate_passed": row.get("gate_passed"),
        "created_at": row["created_at"].isoformat() if row.get("created_at") else None,
    }


def _order_view(row):
    view = dict(row)
    view["id"] = str(row["id"])
    view["dataset_id"] = str(row["dataset_id"]) if row.get("dataset_id") else None
    view["library_id"] = str(row["library_id"])
    view["used_library_id"] = str(row["library_id"])
    view["created_by"] = str(row["created_by"]) if row.get("created_by") else None
    view["closed_by"] = str(row["closed_by"]) if row.get("closed_by") else None
    view["opened_at"] = row["opened_at"].isoformat() if row.get("opened_at") else None
    view["closed_at"] = row["closed_at"].isoformat() if row.get("closed_at") else None
    view["recomputed_at"] = row["recomputed_at"].isoformat() if row.get("recomputed_at") else None
    view["created_at"] = row["created_at"].isoformat() if row.get("created_at") else None
    view["library"] = {
        "id": str(row["library_id"]),
        "code": row.get("library_code"),
        "name": row.get("library_name"),
        "kind": row.get("library_kind"),
    }
    return view


def _public_decision(decision):
    return {
        key: value for key, value in decision.items()
        if key not in ("baseline_records",)
    } | {"baseline_records": decision.get("baseline_records", [])}


# ------------------------------------------------------------- library catalog

def register_library(actor_id, data):
    rows = [row.model_dump() for row in data.rows]
    identifiers = [row["id"] for row in rows]
    if len(set(identifiers)) != len(identifiers):
        raise Problem(422, "duplicate_reference", "Reference slice IDs must be unique within a library.")
    checksum = hashlib.sha256(
        json.dumps(rows, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()
    with pool.connection() as conn:
        item, created = lib_model.insert(
            conn, code=data.code, name=data.name, kind=data.kind, dataset_id=data.dataset_id,
            meta_alpha=data.meta_alpha, rows=rows, checksum=checksum, actor_id=actor_id,
        )
        if item["checksum"] != checksum:
            raise Problem(409, "library_code_conflict",
                           "That library code already identifies different reference slices.")
        if created:
            audit.record(conn, actor_id, "library.registered", item["id"],
                         {"code": data.code, "kind": data.kind, "references": len(rows)})
    return _library_summary(item)


def list_libraries(limit, offset):
    with pool.connection() as conn:
        return [_library_summary(row) for row in lib_model.list_recent(conn, limit, offset)]


def library_detail(library_id):
    with pool.connection() as conn:
        row = lib_model.get(conn, library_id)
    if row is None:
        raise Problem(404, "library_missing", "Neighbor library was not found.")
    detail = _library_summary(row)
    detail["references"] = row["references"]
    detail["reference_ids"] = row["reference_ids"]
    detail["checksum"] = row["checksum"]
    detail["evaluation"] = row["evaluation"]
    return detail


# ------------------------------------------------------------------ selection

def run_selection(dataset_id, params, library_ids=None, actor_id=None, persist=True):
    with pool.connection() as conn:
        dataset = datasets_model.retrieve(conn, dataset_id)
        if dataset is None:
            raise Problem(404, "dataset_missing", "Observation batch was not found.")
        if library_ids:
            libraries = [lib_model.get(conn, library_id) for library_id in library_ids]
            if any(library is None for library in libraries):
                raise Problem(404, "library_missing", "One or more neighbor libraries were not found.")
        else:
            summaries = lib_model.list_for_dataset(conn, dataset_id)
            libraries = [lib_model.get(conn, row["id"]) for row in summaries]
        if not libraries:
            raise Problem(409, "no_neighbor_libraries",
                           "No neighbor libraries are registered for this batch.")
        specs = [{
            "id": library["id"], "code": library["code"], "name": library["name"],
            "kind": library["kind"], "rows": library["references"],
            "meta_alpha": float(library["meta_alpha"] or 2.0),
        } for library in libraries]

    decision = neighbor.build_selection(dataset["rows"], params, specs)

    if persist:
        with pool.connection() as conn:
            scores = list(decision.get("candidates", []))
            if decision.get("original_score"):
                scores.append(decision["original_score"])
            for score in scores:
                try:
                    lib_id = UUID(score["library_id"])
                except (ValueError, TypeError):
                    continue
                if lib_model.get(conn, lib_id) is not None:
                    lib_model.update_evaluation(conn, lib_id, score)
            if actor_id is not None:
                audit.record(conn, actor_id, "shift.selection", dataset_id, {
                    "chosen_library_id": decision["chosen_library_id"],
                    "frontier_ids": decision["frontier_ids"],
                    "gate_failed": [item["library_code"] for item in decision["gate_failed"]],
                    "eliminated": [item["library_code"] for item in decision["eliminated"]],
                })
    return decision


def selection_response(decision):
    return _public_decision(decision)


# ------------------------------------------------------------------- desk state

def desk_snapshot():
    with pool.connection() as conn:
        state = desk_model.ensure_state(conn, settings.slot_capacity)
        active = lib_model.get(conn, state["active_library_id"]) if state["active_library_id"] else None
        groups = [dict(group) for group in desk_model.reservation_groups(conn)]
        occupied = desk_model.occupied_slot_count(conn)
        open_count = conn.execute(
            "SELECT count(*) AS n FROM shift_orders WHERE status='open'").fetchone()["n"]
        closed_count = conn.execute(
            "SELECT count(*) AS n FROM shift_orders WHERE status='closed'").fetchone()["n"]
        events = [dict(event) for event in desk_model.recent_events(conn, 12)]
        capacity = state["capacity"]
        active_id = state["active_library_id"]
    return {
        "capacity": int(capacity),
        "occupied_slots": int(occupied),
        "available_slots": max(0, int(capacity) - int(occupied)),
        "active_library": _library_summary(active),
        "active_library_id": str(active_id) if active_id else None,
        "reservations": groups,
        "orders": {"open": int(open_count), "closed": int(closed_count)},
        "recent_events": [_event_view(event) for event in events],
    }


def _event_view(event):
    return {
        "confirmation_seq": event["confirmation_seq"],
        "kind": event["kind"],
        "resource_id": str(event["resource_id"]) if event.get("resource_id") else None,
        "status": event["status"],
        "result": event.get("result"),
        "error": event.get("error"),
        "created_at": event["created_at"].isoformat() if event.get("created_at") else None,
        "applied_at": event["applied_at"].isoformat() if event.get("applied_at") else None,
    }


def set_capacity(actor_id, capacity):
    with pool.connection() as conn:
        state = desk_model.ensure_state(conn, settings.slot_capacity)
        occupied = desk_model.occupied_slot_count(conn)
        if capacity < occupied:
            raise Problem(409, "capacity_too_small",
                          f"{occupied} distinct reference slices are currently occupying slots.")
        desk_model.set_capacity(conn, capacity)
        audit.record(conn, actor_id, "desk.capacity_set", "desk-state", {"capacity": capacity})
    return desk_snapshot()


# ----------------------------------------------------------------------- orders

def create_order(actor_id, data, idempotency_key):
    code = data.code or f"SO-{uuid4().hex[:10].upper()}"
    with pool.connection() as conn:
        dataset = datasets_model.retrieve(conn, data.dataset_id)
        if dataset is None:
            raise Problem(404, "dataset_missing", "Observation batch was not found.")
        if data.library_id is not None:
            library = lib_model.get(conn, data.library_id)
            if library is None:
                raise Problem(404, "library_missing", "Neighbor library was not found.")
        else:
            state = desk_model.ensure_state(conn, settings.slot_capacity)
            if state["active_library_id"] is None:
                raise Problem(409, "no_active_library",
                               "Install a neighbor library before opening shift orders.")
            library = lib_model.get(conn, state["active_library_id"])
        order = desk_model.insert_order(
            conn, code=code, dataset_id=data.dataset_id, library_id=library["id"],
            slice_ids=library["reference_ids"], actor_id=actor_id, request_key=idempotency_key,
        )
        if order is None:
            order = conn.execute(
                "SELECT * FROM shift_orders WHERE created_by=%s AND request_key=%s",
                (actor_id, idempotency_key),
            ).fetchone()
        event = desk_model.insert_event(
            conn, rack.KIND_ORDER_OPEN, order["id"], actor_id, idempotency_key,
            {"order_id": str(order["id"]), "library_id": str(library["id"]),
             "slice_ids": list(library["reference_ids"]), "code": code},
        )
        if event is None and idempotency_key is not None:
            desk_model.event_by_key(conn, actor_id, idempotency_key)
        audit.record(conn, actor_id, "shift_order.opened", order["id"],
                     {"code": code, "library_code": library["code"]})
    drain_desk()
    return order_detail(order["id"])


def list_orders(limit, offset):
    with pool.connection() as conn:
        return [_order_view(row) for row in desk_model.list_orders(conn, limit, offset)]


def order_detail(order_id):
    try:
        order_uuid = UUID(str(order_id))
    except (ValueError, TypeError):
        raise Problem(404, "order_missing", "Shift order was not found.") from None
    with pool.connection() as conn:
        order = desk_model.retrieve_order(conn, order_uuid)
    if order is None:
        raise Problem(404, "order_missing", "Shift order was not found.")
    return _order_view(order)


def close_order(actor_id, order_id, idempotency_key):
    order_uuid = UUID(str(order_id))
    with pool.connection() as conn:
        order = desk_model.retrieve_order(conn, order_uuid, lock=True)
        if order is None:
            raise Problem(404, "order_missing", "Shift order was not found.")
        if order["status"] == rack.ORDER_CLOSED:
            return {**_order_view(order), "replayed": True,
                    "close_result": {"replayed": True, "status": rack.ORDER_CLOSED}}
        event_key = idempotency_key or f"order-close:{order_uuid}:{actor_id}"
        try:
            event = desk_model.insert_event(
                conn, rack.KIND_ORDER_CLOSE, order_uuid, actor_id, event_key,
                {"order_id": str(order_uuid)},
            )
        except psycopg.errors.UniqueViolation:
            # Another confirmation already closed this order; its event is queued.
            conn.rollback()
            event = None
        if event is None:
            event = desk_model.event_by_key(conn, actor_id, event_key)
        audit.record(conn, actor_id, "shift_order.close_requested", order_uuid,
                     {"idempotency_key": event_key})
    drain_desk()
    detail = order_detail(order_uuid)
    close_result = _latest_event_result(order_uuid, rack.KIND_ORDER_CLOSE)
    detail["replayed"] = bool(close_result and close_result.get("replayed"))
    detail["close_result"] = close_result
    return detail


def _latest_event_result(resource_id, kind):
    with pool.connection() as conn:
        row = conn.execute(
            "SELECT result, status, confirmation_seq FROM desk_events "
            "WHERE resource_id=%s AND kind=%s ORDER BY confirmation_seq DESC LIMIT 1",
            (resource_id, kind),
        ).fetchone()
    return dict(row["result"]) if row and row["result"] is not None else (
        {"status": row["status"], "confirmation_seq": row["confirmation_seq"]} if row else None
    )


# ------------------------------------------------------------------- install

def install_library(actor_id, data, idempotency_key):
    with pool.connection() as conn:
        library = lib_model.get(conn, data.library_id)
        if library is None:
            raise Problem(404, "library_missing", "Neighbor library was not found.")

    decision = None
    enforcement = None
    if library["dataset_id"] is not None:
        decision = run_selection(library["dataset_id"], data.parameters, actor_id=actor_id)
        target_id = str(library["id"])
        if library["kind"] == neighbor.CANDIDATE_KIND:
            score = next((row for row in decision["candidates"]
                          if row["library_id"] == target_id), None)
            if score is None or not score.get("gate_passed"):
                raise Problem(409, "gate_not_met",
                              "The candidate's same-batch holdout MAE did not pass the original threshold.")
            if score.get("eliminated"):
                winner = next((item for item in decision["eliminated"]
                               if item["library_id"] == target_id), None)
                by = winner["eliminated_by_code"] if winner else "another library"
                raise Problem(409, "library_dominated",
                              f"Library {library['code']} was eliminated by the safer library {by}.")
            enforcement = {"chosen_library_id": decision["chosen_library_id"],
                           "frontier_ids": decision["frontier_ids"]}

    payload = {
        "library_id": str(library["id"]),
        "slice_ids": list(library["reference_ids"]),
    }
    if enforcement:
        payload["selection"] = enforcement
    with pool.connection() as conn:
        try:
            event = desk_model.insert_event(
                conn, rack.KIND_LIBRARY_INSTALL, library["id"], actor_id,
                idempotency_key, payload,
            )
        except psycopg.errors.UniqueViolation:
            conn.rollback()
            event = None
        if event is None and idempotency_key is not None:
            event = desk_model.event_by_key(conn, actor_id, idempotency_key)
        audit.record(conn, actor_id, "library.install_requested", library["id"],
                     {"code": library["code"], "idempotency_key": idempotency_key})
    drain_results = drain_desk()

    installation = _latest_event_result(library["id"], rack.KIND_LIBRARY_INSTALL)
    recomputed = []
    if installation and installation.get("installed"):
        recomputed = recompute_open_orders_after_switch(library["id"])

    return {
        "installation": installation,
        "drain": drain_results,
        "recomputed_orders": recomputed,
        "selection": selection_response(decision) if decision is not None else None,
        "desk": desk_snapshot(),
    }


# ------------------------------------------------------- offline recomputation

def recompute_open_orders_after_switch(new_library_id):
    with pool.connection() as conn:
        queued = desk_model.mark_recompute_queued_for_library_change(conn, new_library_id)
        order_ids = [row["id"] for row in queued]
    return [recompute_order(order_id) for order_id in order_ids]


def recompute_queued_orders():
    with pool.connection() as conn:
        order_ids = [row["id"] for row in desk_model.queued_orders(conn)]
    return [recompute_order(order_id) for order_id in order_ids]


def recompute_order(order_id):
    order_uuid = UUID(str(order_id))
    with pool.connection() as conn:
        order = desk_model.retrieve_order(conn, order_uuid)
        if order is None:
            return {"order_id": str(order_uuid), "recompute_status": "missing"}
        library = lib_model.get(conn, order["library_id"])
        dataset = datasets_model.retrieve(conn, order["dataset_id"]) if order["dataset_id"] else None
        if library is None or dataset is None:
            desk_model.set_recompute_result(conn, order_uuid, "failed",
                                            {"error": "The order's library or batch is missing."})
            return {"order_id": str(order_uuid), "recompute_status": "failed"}
        rows = dataset["rows"]
        reference_rows = library["references"]
        meta_alpha = float(library["meta_alpha"] or 2.0)
        library_id = str(library["id"])
    try:
        report = algorithm.evaluate_reference_library(
            rows, Parameters(meta_alpha=meta_alpha), reference_rows, library_id=library_id
        )
        summary = {
            "library_id": library_id,
            "library_code": library["code"],
            "metrics": report["metrics"],
            "handoff": handoff_rule(report),
            "reference_library": report["diagnostics"].get("reference_library"),
        }
        with pool.connection() as conn:
            desk_model.set_recompute_result(conn, order_uuid, "done", summary)
            audit.record(conn, None, "shift_order.recomputed", order_uuid,
                         {"library_code": library["code"], "holdout_mae": report["metrics"]["holdout_mae"]})
        return {"order_id": str(order_uuid), "recompute_status": "done",
                "library_id": library_id, "holdout_mae": report["metrics"]["holdout_mae"]}
    except Exception as exc:  # offline recompute must not undo the install
        logger.exception("Offline recompute failed for order %s", order_uuid)
        with pool.connection() as conn:
            desk_model.set_recompute_result(conn, order_uuid, "failed", {"error": str(exc)[:300]})
        return {"order_id": str(order_uuid), "recompute_status": "failed", "error": str(exc)[:300]}


# ------------------------------------------------------- ordered event draining

def _reservation_owner_map(rows):
    owners: dict[str, set[str]] = {}
    for (kind, owner_id), slice_ids in rows.items():
        token = rack.library_owner(owner_id) if kind == "library" else rack.order_owner(owner_id)
        owners[token] = set(slice_ids)
    return owners


def apply_event(conn, event):
    kind = event["kind"]
    payload = event["payload"] or {}
    seq = event["confirmation_seq"]
    actor_id = event["actor_id"]

    if kind == rack.KIND_ORDER_OPEN:
        order_id = UUID(str(payload["order_id"]))
        slice_ids = [str(slice_id) for slice_id in payload.get("slice_ids", [])]
        desk_model.add_order_reservation(conn, order_id, slice_ids)
        conn.execute(
            "UPDATE shift_orders SET confirmation_seq=%s WHERE id=%s AND confirmation_seq IS NULL",
            (seq, order_id),
        )
        result = {
            "order_id": str(order_id), "status": rack.ORDER_OPEN,
            "reserved_slice_count": len(set(slice_ids)),
            "occupied_slots": int(desk_model.occupied_slot_count(conn)),
        }
        desk_model.set_event_result(conn, seq, rack.STATUS_APPLIED, result)
        return result

    if kind == rack.KIND_ORDER_CLOSE:
        order_id = UUID(str(payload["order_id"]))
        order = desk_model.retrieve_order(conn, order_id, lock=True)
        if order is None:
            error = f"Order {order_id} disappeared before its close event applied."
            desk_model.set_event_result(conn, seq, rack.STATUS_FAILED, None, error)
            return {"status": "failed", "error": error}
        if order["status"] == rack.ORDER_CLOSED:
            result = {"order_id": str(order_id), "status": rack.ORDER_CLOSED, "replayed": True,
                      "released_slice_ids": [], "slots_freed": 0,
                      "occupied_slots": int(desk_model.occupied_slot_count(conn))}
            desk_model.set_event_result(conn, seq, rack.STATUS_APPLIED, result)
            return result
        released = [row["slice_id"] for row in conn.execute(
            "SELECT slice_id FROM slot_reservations WHERE owner_kind='order' AND owner_id=%s ORDER BY slice_id",
            (order_id,)).fetchall()]
        before = int(desk_model.occupied_slot_count(conn))
        desk_model.remove_order_reservation(conn, order_id)
        closed = desk_model.mark_closed(conn, order_id, actor_id, seq)
        after = int(desk_model.occupied_slot_count(conn))
        result = {"order_id": str(order_id), "status": rack.ORDER_CLOSED, "replayed": False,
                  "released_slice_ids": released, "slots_freed": max(0, before - after),
                  "occupied_slots": after}
        desk_model.set_event_result(conn, seq, rack.STATUS_APPLIED, result)
        if closed:
            audit.record(conn, actor_id, "shift_order.closed", order_id,
                         {"slots_freed": result["slots_freed"], "confirmation_seq": seq})
        return result

    if kind == rack.KIND_LIBRARY_INSTALL:
        library_id = UUID(str(payload["library_id"]))
        library = lib_model.get(conn, library_id)
        if library is None:
            error = f"Library {library_id} disappeared before install applied."
            desk_model.set_event_result(conn, seq, rack.STATUS_FAILED, None, error)
            return {"status": "failed", "error": error}
        state = desk_model.ensure_state(conn, settings.slot_capacity)
        reservations = _reservation_owner_map(desk_model.reservation_slice_sets(conn))
        candidate_ids = [str(slice_id) for slice_id in payload.get("slice_ids", library["reference_ids"])]
        report = rack.install_capacity_report(int(state["capacity"]), reservations, candidate_ids)
        if not report["fits"]:
            result = {"installed": False, "reason": "slot_capacity", **report}
            desk_model.set_event_result(conn, seq, rack.STATUS_SKIPPED, result)
            audit.record(conn, actor_id, "library.install_skipped", library_id,
                         {"required_slots": report["required_slots"], "capacity": report["capacity"]})
            return result
        previous_active = state["active_library_id"]
        desk_model.replace_library_reservation(conn, library_id, candidate_ids)
        desk_model.set_active(conn, library_id)
        result = {
            "installed": True,
            "confirmation_seq": seq,
            "library_id": str(library_id),
            "replaced_library_id": str(previous_active) if previous_active else None,
            "occupied_slots": report["required_slots"],
            **{key: report[key] for key in (
                "capacity", "current_occupied_slots", "required_slots", "candidate_slots",
                "shared_with_open_orders", "new_slots", "shared_slice_ids")},
        }
        desk_model.set_event_result(conn, seq, rack.STATUS_APPLIED, result)
        audit.record(conn, actor_id, "library.installed", library_id,
                     {"code": library["code"], "confirmation_seq": seq,
                      "shared_with_open_orders": report["shared_with_open_orders"]})
        return result

    error = f"Unknown desk event kind: {kind}"
    desk_model.set_event_result(conn, seq, rack.STATUS_FAILED, None, error)
    return {"status": "failed", "error": error}


def drain_desk():
    """Apply all confirmed events in confirmation-sequence order under one lock."""
    with pool.connection() as conn:
        conn.execute("SELECT pg_advisory_xact_lock(%s)", (DESK_ADVISORY_KEY,))
        events = desk_model.pending_events(conn)
        return [
            {"confirmation_seq": event["confirmation_seq"], "kind": event["kind"],
             "result": apply_event(conn, event)}
            for event in events
        ]
