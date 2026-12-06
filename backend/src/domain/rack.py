"""Slot accounting and confirmation-ordered desk for the library handover.

The instrument rack has a fixed number of reference slots (``capacity``). Each
distinct reference slice occupies one slot; a slice shared by an installed
library and one or more open orders still occupies exactly one slot
(“共用参照片只占一位”).

Reservations are grouped by owner:

* ``library:<library_id>`` — the single currently installed library placement,
  replaced atomically on every successful install;
* ``order:<order_id>`` — the reference set an open order was confirmed with.
  Open orders keep the library recorded on the order (the original library
  after a switch) and are recomputed offline against it; closing an order
  (销单) releases that owner's reservation (腾位).

Every close/install intent receives a monotonic confirmation sequence and the
queue is applied strictly in that order (“并发销单和装库按确认顺序处理”).
Closing an already closed order — or repeating a close request with the same
idempotency key — returns the prior result and never releases slots twice
(“重试销单不重复腾位”). When the ordered post-switch occupancy exceeds capacity,
the install is skipped and the incumbent library remains in use
(“都装不下就沿用原库”); each order always reports the library it used
(“按单回读所用的库”).

This module is pure-Python and thread-safe; the PostgreSQL/HTTP layer in
:mod:`src.services.desk` mirrors the same rules with row locks and an advisory
lock so multiple API processes linearize identically.
"""
from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Mapping


LIBRARY_OWNER_PREFIX = "library:"
ORDER_OWNER_PREFIX = "order:"

KIND_ORDER_OPEN = "order.open"
KIND_ORDER_CLOSE = "order.close"
KIND_LIBRARY_INSTALL = "library.install"

STATUS_CONFIRMED = "confirmed"
STATUS_APPLIED = "applied"
STATUS_SKIPPED = "skipped"
STATUS_FAILED = "failed"

ORDER_OPEN = "open"
ORDER_CLOSED = "closed"


class DeskError(ValueError):
    """Base class for desk state errors."""


class OrderNotFound(DeskError):
    def __init__(self, order_id: str):
        super().__init__(f"Shift order {order_id} was not found.")
        self.order_id = order_id


class SlotCapacityExceeded(DeskError):
    def __init__(self, capacity: int, required_slots: int, occupied_slots: int):
        super().__init__(
            f"Library needs {required_slots} distinct slots but capacity is {capacity} "
            f"(currently {occupied_slots} occupied)."
        )
        self.capacity = capacity
        self.required_slots = required_slots
        self.occupied_slots = occupied_slots


def library_owner(library_id: str) -> str:
    return f"{LIBRARY_OWNER_PREFIX}{library_id}"


def order_owner(order_id: str) -> str:
    return f"{ORDER_OWNER_PREFIX}{order_id}"


def union_slice_ids(reservations: Mapping[str, Iterable[str]]) -> frozenset[str]:
    """Union of every owner's slice ids; shared slices collapse to one slot."""
    union: set[str] = set()
    for slice_ids in reservations.values():
        union.update(slice_ids)
    return frozenset(union)


def order_pinned_slices(reservations: Mapping[str, Iterable[str]]) -> frozenset[str]:
    pinned: set[str] = set()
    for owner, slice_ids in reservations.items():
        if owner.startswith(ORDER_OWNER_PREFIX):
            pinned.update(slice_ids)
    return frozenset(pinned)


def post_install_slice_set(
    reservations: Mapping[str, Iterable[str]], candidate_slice_ids: Iterable[str]
) -> frozenset[str]:
    """Occupancy after replacing the active library with a candidate.

    The previous library placement is superseded; reference slices still pinned
    by open orders remain, and candidate/order overlaps count once.
    """
    return order_pinned_slices(reservations) | frozenset(candidate_slice_ids)


def install_capacity_report(
    capacity: int,
    reservations: Mapping[str, Iterable[str]],
    candidate_slice_ids: Iterable[str],
) -> dict[str, Any]:
    candidate = frozenset(candidate_slice_ids)
    required = post_install_slice_set(reservations, candidate)
    current = union_slice_ids(reservations)
    pinned = order_pinned_slices(reservations)
    shared = candidate & pinned
    return {
        "capacity": int(capacity),
        "current_occupied_slots": len(current),
        "required_slots": len(required),
        "candidate_slots": len(candidate),
        "shared_with_open_orders": len(shared),
        "new_slots": len(candidate - pinned),
        "fits": len(required) <= int(capacity),
        "shared_slice_ids": sorted(shared),
    }


@dataclass
class OrderState:
    order_id: str
    library_id: str
    slice_ids: list[str]
    code: str | None = None
    status: str = ORDER_OPEN
    open_seq: int | None = None
    close_seq: int | None = None
    close_key: str | None = None
    released_slice_ids: list[str] = field(default_factory=list)
    replay_count: int = 0

    def view(self) -> dict[str, Any]:
        return {
            "order_id": self.order_id,
            "code": self.code,
            "library_id": self.library_id,
            "used_library_id": self.library_id,
            "status": self.status,
            "slice_count": len(self.slice_ids),
            "open_confirmation_seq": self.open_seq,
            "close_confirmation_seq": self.close_seq,
            "close_key": self.close_key,
            "released_slice_ids": list(self.released_slice_ids),
            "replay_count": self.replay_count,
        }


class HandoverDesk:
    """In-memory, thread-safe reference implementation of the shift desk."""

    def __init__(
        self,
        capacity: int,
        original_library_id: str = "original",
        original_slice_ids: Iterable[str] = (),
    ):
        if int(capacity) < 1:
            raise DeskError("Slot capacity must be at least one.")
        self.capacity = int(capacity)
        self.active_library_id = str(original_library_id)
        self.reservations: dict[str, set[str]] = {}
        original_ids = list(dict.fromkeys(str(slice_id) for slice_id in original_slice_ids))
        if original_ids:
            if len(set(original_ids)) > self.capacity:
                raise SlotCapacityExceeded(self.capacity, len(set(original_ids)), 0)
            self.reservations[library_owner(self.active_library_id)] = set(original_ids)
        self.orders: dict[str, OrderState] = {}
        self.events: list[dict[str, Any]] = []
        self._key_to_seq: dict[str, int] = {}
        self._seq = 0
        self._lock = threading.RLock()

    # ------------------------------------------------------------------ queries
    def occupied_slots(self) -> int:
        with self._lock:
            return len(union_slice_ids(self.reservations))

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "capacity": self.capacity,
                "active_library_id": self.active_library_id,
                "occupied_slots": len(union_slice_ids(self.reservations)),
                "reservations": {owner: sorted(ids) for owner, ids in sorted(self.reservations.items())},
                "orders": {oid: order.view() for oid, order in sorted(self.orders.items())},
                "event_count": len(self.events),
                "last_confirmation_seq": self._seq,
                "events": [dict(event) for event in self.events],
            }

    def get_order(self, order_id: str) -> OrderState:
        with self._lock:
            order = self.orders.get(str(order_id))
            if order is None:
                raise OrderNotFound(str(order_id))
            return order

    def read_order_library(self, order_id: str) -> dict[str, Any]:
        """Read back the library the order actually used (never the active one)."""
        order = self.get_order(order_id)
        return {"order_id": order.order_id, "library_id": order.library_id,
                "used_library_id": order.library_id, "status": order.status}

    # ------------------------------------------------------------- confirmation
    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def submit(
        self,
        kind: str,
        resource_id: str,
        payload: Mapping[str, Any],
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Record a confirmed intent and assign its confirmation sequence.

        A repeated idempotency key returns the original event instead of
        allocating a new sequence.
        """
        with self._lock:
            if idempotency_key is not None and idempotency_key in self._key_to_seq:
                original_seq = self._key_to_seq[idempotency_key]
                return next(event for event in self.events if event["confirmation_seq"] == original_seq)
            seq = self._next_seq()
            event = {
                "confirmation_seq": seq,
                "kind": kind,
                "resource_id": str(resource_id),
                "idempotency_key": idempotency_key,
                "payload": dict(payload),
                "status": STATUS_CONFIRMED,
                "result": None,
                "error": None,
            }
            self.events.append(event)
            if idempotency_key is not None:
                self._key_to_seq[idempotency_key] = seq
            return dict(event)

    def drain(self) -> list[dict[str, Any]]:
        """Apply every confirmed event in confirmation-sequence order."""
        with self._lock:
            for event in self.events:
                if event["status"] != STATUS_CONFIRMED:
                    continue
                try:
                    event["result"] = self._apply(event)
                    event["status"] = STATUS_APPLIED
                except SlotCapacityExceeded as exc:
                    event["status"] = STATUS_SKIPPED
                    event["result"] = {
                        "installed": False,
                        "reason": "slot_capacity",
                        "capacity": exc.capacity,
                        "required_slots": exc.required_slots,
                        "occupied_slots": exc.occupied_slots,
                    }
                except Exception as exc:  # keep the ordered queue moving
                    event["status"] = STATUS_FAILED
                    event["error"] = str(exc)
            return [dict(event) for event in self.events]

    def apply_now(
        self,
        kind: str,
        resource_id: str,
        payload: Mapping[str, Any],
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        """Submit and immediately drain; the event is applied under one lock."""
        with self._lock:
            event = self.submit(kind, resource_id, payload, idempotency_key)
            if event["status"] == STATUS_CONFIRMED:
                self.drain()
            stored = next(e for e in self.events if e["confirmation_seq"] == event["confirmation_seq"])
            return dict(stored)

    # --------------------------------------------------------------- operations
    def open_order(
        self,
        order_id: str,
        library_id: str,
        slice_ids: Iterable[str],
        code: str | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        ids = list(dict.fromkeys(str(slice_id) for slice_id in slice_ids))
        event = self.apply_now(
            KIND_ORDER_OPEN, order_id,
            {"order_id": str(order_id), "library_id": str(library_id), "slice_ids": ids, "code": code},
            idempotency_key,
        )
        return {"event": event, "order": self.get_order(order_id).view()}

    def close_order(
        self,
        order_id: str,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        event = self.apply_now(
            KIND_ORDER_CLOSE, order_id, {"order_id": str(order_id)}, idempotency_key
        )
        return {"event": event, "order": self.get_order(order_id).view()}

    def install_library(
        self,
        library_id: str,
        slice_ids: Iterable[str],
        selection: Mapping[str, Any] | None = None,
        idempotency_key: str | None = None,
    ) -> dict[str, Any]:
        ids = list(dict.fromkeys(str(slice_id) for slice_id in slice_ids))
        payload: dict[str, Any] = {"library_id": str(library_id), "slice_ids": ids}
        if selection is not None:
            payload["selection"] = dict(selection)
        event = self.apply_now(KIND_LIBRARY_INSTALL, library_id, payload, idempotency_key)
        return {
            "event": event,
            "installed": event["status"] == STATUS_APPLIED
            and bool((event.get("result") or {}).get("installed", False)),
            "desk": self.snapshot(),
        }

    # ----------------------------------------------------------------- effects
    def _apply(self, event: dict[str, Any]) -> dict[str, Any]:
        kind = event["kind"]
        payload = event["payload"]
        seq = event["confirmation_seq"]
        if kind == KIND_ORDER_OPEN:
            return self._apply_order_open(seq, payload)
        if kind == KIND_ORDER_CLOSE:
            return self._apply_order_close(seq, payload, event.get("idempotency_key"))
        if kind == KIND_LIBRARY_INSTALL:
            return self._apply_library_install(seq, payload)
        raise DeskError(f"Unknown desk event kind: {kind}")

    def _apply_order_open(self, seq: int, payload: Mapping[str, Any]) -> dict[str, Any]:
        order_id = str(payload["order_id"])
        library_id = str(payload["library_id"])
        slice_ids = list(payload.get("slice_ids", []))
        order = self.orders.get(order_id)
        if order is None:
            order = OrderState(
                order_id=order_id, library_id=library_id, slice_ids=slice_ids,
                code=payload.get("code"), open_seq=seq,
            )
            self.orders[order_id] = order
        else:
            # Re-confirmation of the same order is an idempotent upsert.
            order.library_id = library_id
            order.slice_ids = slice_ids
            order.open_seq = order.open_seq or seq
        self.reservations[order_owner(order_id)] = set(slice_ids)
        return {
            "order_id": order_id,
            "status": order.status,
            "library_id": library_id,
            "reserved_slice_count": len(set(slice_ids)),
            "occupied_slots": len(union_slice_ids(self.reservations)),
        }

    def _apply_order_close(self, seq: int, payload: Mapping[str, Any], close_key: str | None) -> dict[str, Any]:
        order_id = str(payload["order_id"])
        order = self.orders.get(order_id)
        if order is None:
            raise OrderNotFound(order_id)
        if order.status == ORDER_CLOSED:
            # Retried closure: do not touch reservations a second time.
            order.replay_count += 1
            return {
                "order_id": order_id,
                "status": ORDER_CLOSED,
                "replayed": True,
                "replay_count": order.replay_count,
                "released_slice_ids": [],
                "slots_freed": 0,
                "occupied_slots": len(union_slice_ids(self.reservations)),
            }
        before = union_slice_ids(self.reservations)
        owner = order_owner(order_id)
        released_ids = sorted(self.reservations.pop(owner, set()))
        after = union_slice_ids(self.reservations)
        order.status = ORDER_CLOSED
        order.close_seq = seq
        order.close_key = close_key
        order.released_slice_ids = released_ids
        return {
            "order_id": order_id,
            "status": ORDER_CLOSED,
            "replayed": False,
            "released_slice_ids": released_ids,
            "slots_freed": len(before - after),
            "occupied_slots": len(after),
        }

    def _apply_library_install(self, seq: int, payload: Mapping[str, Any]) -> dict[str, Any]:
        library_id = str(payload["library_id"])
        candidate_ids = list(dict.fromkeys(str(slice_id) for slice_id in payload.get("slice_ids", [])))
        report = install_capacity_report(self.capacity, self.reservations, candidate_ids)
        if not report["fits"]:
            raise SlotCapacityExceeded(
                self.capacity, report["required_slots"], report["current_occupied_slots"]
            )
        previous_library = self.active_library_id
        self.reservations.pop(library_owner(previous_library), None)
        self.reservations[library_owner(library_id)] = set(candidate_ids)
        self.active_library_id = library_id
        return {
            "installed": True,
            "confirmation_seq": seq,
            "library_id": library_id,
            "replaced_library_id": previous_library,
            "capacity": self.capacity,
            "occupied_slots": report["required_slots"],
            "candidate_slots": report["candidate_slots"],
            "shared_with_open_orders": report["shared_with_open_orders"],
            "new_slots": report["new_slots"],
            "shared_slice_ids": report["shared_slice_ids"],
        }


# Descriptive alias for callers that prefer the rack vocabulary.
SlotRack = HandoverDesk


def run_confirmed_in_order(
    operations: Iterable[tuple[str, str, dict[str, Any]]],
    capacity: int,
    original_library_id: str = "original",
    original_slice_ids: Iterable[str] = (),
) -> HandoverDesk:
    """Convenience helper: submit ``(kind, resource_id, payload)`` in given order."""
    desk = HandoverDesk(capacity, original_library_id, original_slice_ids)
    for kind, resource_id, payload in operations:
        desk.submit(kind, resource_id, payload)
    desk.drain()
    return desk
